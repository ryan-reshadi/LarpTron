# Full-suite failure ledger

This file records the post-fix full-suite result and every remaining non-green
test. It is the evidence behind `PROJECT_STATE.md`, not a list of accepted
product gaps.

**Final result:** **10,046 passed, 339 skipped, 76 failed**.

## Baseline comparison

- Baseline worktree: `8c5c816`, the parent of this pass (detached worktree outside the repo).
- Baseline command: `PYTHONPATH=<baseline>/src <repo>/.venv/Scripts/python.exe -m pytest -q -rf --tb=line -p no:randomly`.
- Baseline result: **9,917 passed, 340 skipped, 126 failed**.
- Pre-fix result in this tree: **9,991 passed, 340 skipped, 126 failed**.
- The sorted 126 failure node IDs were identical between the two runs. No
  failure ID was introduced by this pass.
- This pass fixed 50 of those 126. The remaining 76 node IDs all exist in the
  baseline set.
- Two of the 76 now report a later failure because a fixture-only repair
  restores production engine/agent registration after the test harness clears
  the registries. `test_system_builder_discovers_skills` now fails on the empty
  skill directory instead of `No inference engine available`, and
  `test_agent_ask_with_skills_available` now reaches Ollama and fails on the
  missing `qwen3.5:4b` model.
- One more ID, `TestGoogleTasksLive::test_sync_returns_documents`, now reports
  `GoogleAuthError: No Google access token at ...` instead of
  `httpx.LocalProtocolError: Illegal header value b'Bearer '` because
  `google_auth.call_with_refresh` rejects an empty token before it builds a
  header.
- The other 73 failure messages are unchanged. No new node ID and no new
  product failure was introduced.

Collected-test reconciliation: baseline collected `9,917 + 340 + 126 = 10,383`
test items. The final tree collects `10,046 + 339 + 76 = 10,461`, which is 78
more items. Those 78 are tests added by this branch, and every one passes (the
final failure set is a subset of the baseline set). The passed count rose by
129: 50 previously failing tests now pass, one baseline skip now passes, and
the 78 added tests pass. The skipped count fell by one and the failed count
fell by 50.

These tests failed in the baseline and pass now.

| Area | Count | Change |
|---|---:|---|
| Daemon identity tests | 32 | The fixture compares simulated procfs paths with `Path.as_posix()`, so the Linux simulation works on Windows. |
| Scanner quick checks | 1 | `run_all()`/`run_quick()` use the real host platform; Windows does not run Linux LUKS checks. |
| Loop guard | 1 | The test now asserts the documented Python threshold: `max_identical_calls` is the number of calls allowed before the next one blocks. The Rust branch still asserts that the second identical call blocks. Production code is unchanged. |
| Model conversion hint | 1 | The assertion removes rich panel borders and collapses whitespace before checking both hint tokens. Both tokens are still required. |
| Packaging guards | 2 | UTF-8 reads; wheel path comparison uses `as_posix()`. |
| Notarization preflight | 2 | Workflow and subprocess output decoded as UTF-8. |
| Render blueprint | 2 | Fake launcher is a Python script and runs with `sys.executable`, not `/bin/sh`. |
| Installer clone | 1 | Local shallow-source fixture avoids percent-escaped `[` `]` in a `file://` URL. |
| Apple Calendar | 4 | Replaced POSIX-only `%-d`/`%-I` formatting with portable formatting; test comparison updated. |
| Throughput benchmark | 1 | Uses `time.perf_counter()` and a non-zero elapsed floor, so an instant mock still has positive tokens/s. |
| WhatsApp channel | 1 | Missing `npm` raises a handled `RuntimeError`; `connect()` sets `ERROR` instead of crashing. |
| Live Obsidian smoke | 1 | Closes the SQLite store and sync engine before Windows temp-directory cleanup. |
| ADP dataset schema | 1 | Reads the current `conversations`/`messages` schemas and falls back from `raw` to `std`; local regression tests cover both. |

Every test fixed by a code change now passes. The test-only changes are listed
below so no expectation changed without a record.

## Test expectations changed in this pass

| Test file | Nature of the change | What is still asserted |
|---|---|---|
| `tests/agents/test_loop_guard.py` | Corrected the Python expectation to the documented threshold (third identical call blocks); kept the Rust second-call expectation. | Both backends still assert a block and an `identical` reason. |
| `tests/cli/test_model_convert.py` | Removes rich panel borders and collapses whitespace before checking the hint. | Both `ultron host` and `--backend llamacpp` are still required. |
| `tests/workers/test_worker_manager.py` | Expected provider list now includes the new production `local` provider. | `fake` is still present and `freebuff` still raises `UnknownProvider`. |
| `tests/skills/test_integration_live.py` | Fixture re-registers Ollama and the `simple` agent after the global test harness clears registries. No assertion was changed. | All four tests still require installed skills and the real `qwen3.5:4b` model. |
| Daemon, packaging, notarization, render, installer, Apple Calendar, live-smoke tests | Host-portability or cleanup edits (portable paths, UTF-8, Python fixture launcher, SQLite close). | The same product behavior is asserted. |

No assertion coverage was dropped: the loop-guard test's old unconditional
`v2.blocked` assertion is now a `v3.blocked` assertion on the Python backend
and remains a `v2.blocked` assertion on the Rust backend. The model-convert
test still requires both hint tokens, and no failing test was given a blanket
skip. The expected product result did change for the Python loop guard because
the old test contradicted the documented threshold; that change is stated
above, not described as "no assertion changed".

One production hardening change did not change the pass/fail count:
`google_auth.call_with_refresh` now raises `GoogleAuthError` when the stored
access token is empty, instead of building an invalid `Bearer ` header. The
Google Tasks live test still fails because the token file is absent; it now
names that missing credential instead of a protocol error.

## The former "18 other" bucket

The earlier report grouped 18 failures without naming them. Six of those are
fixed above (`test_convert_gguf_shells_and_quantizes`, `test_run_quick_returns_subset`,
the WhatsApp contract case, the throughput case, the loop-guard case and the ADP
case). The other 12 are in the named list below. No row is unnamed or hidden in
an aggregate.

## Remaining failures: one row per cause

Counts add to 76. Exact failure text is copied from the focused reruns; the
only abbreviation is a temporary path prefix, written `<OPENJARVIS_HOME>` or
`<TMP>`. Every remaining failure is caused by an absent machine artifact, an
unavailable operating-system API, or absent credentials; none is a worker,
broker, approval, protocol or E2E regression.

| Cause | Count | Exact failure text | Machine proof and citable reason |
|---|---:|---|---|
| A. Native `openjarvis_rust` extension absent | 49 | `ModuleNotFoundError: No module named 'openjarvis_rust'`; the wrapped form is ``ultron.tools.storage._stubs.MemoryBackendUnavailable: Memory backend unavailable: the native `openjarvis_rust` extension is not installed in this environment``; CLI cases report `assert 1 == 0` with that exception in the result. | In the project venv, `import openjarvis_rust` raises `ModuleNotFoundError`. `rustc --version` reports `rustc: command not found`. The extension is a compiled artifact that needs Rust 1.88+; neither the extension nor the toolchain is on this PC. See [Rust installation](https://www.rust-lang.org/tools/install). |
| B. Windows does not expose POSIX mode bits | 6 | `assert 511 == 448` (directory `0o777` vs required `0o700`), `assert 438 == 384` (file `0o666` vs required `0o600`), and `AssertionError: assert '0o666' == '0o600'` in the credentials test. | `os.name` is `nt`. On Windows, `os.chmod` only changes the read-only flag; other mode bits are ignored. A plain `os.chmod(path, 0o700)` and `secure_mkdir()` both read back as `0o777` for directories, and `secure_create()` reads back as `0o666` for files. See [Python `os.chmod`](https://docs.python.org/3/library/os.html#os.chmod). |
| C. POSIX-only process APIs | 7 | `AttributeError: module 'os' has no attribute 'setsid'` (6 tests); `AttributeError: module 'os' has no attribute 'killpg'` (1 test). | `hasattr(os, "setsid")` and `hasattr(os, "killpg")` are both `False` on this Windows host. These APIs are Unix-only. See [`os.setsid`](https://docs.python.org/3/library/os.html#os.setsid) and [`os.killpg`](https://docs.python.org/3/library/os.html#os.killpg). |
| D. Gemma.cpp model absent | 4 | `FileNotFoundError: gemma.cpp model_path not configured. Download weights from Kaggle and set GEMMA_CPP_MODEL_PATH or configure [engine.gemma_cpp] in ~/.openjarvis/config.toml` | `load_config().engine.gemma_cpp.model_path` is `''` and `tokenizer_path` is `''`; `~/.openjarvis/config.toml` has no `[engine.gemma_cpp]` section. No model file exists. |
| E1. No installed skill directory | 3 | `AssertionError: Should discover skills, got: []`; `AssertionError: assert 'research-and-summarize' in '<available_skills>\n</available_skills>'`; `AssertionError: code-explainer skill should exist` | `C:\Users\ryanr\.openjarvis\skills` does not exist (`Path.exists()` is `False`). The live test requires installed `research-and-summarize`, `code-explainer` and `math-solver` skills. None is bundled under those names. |
| E2. Requested Ollama model absent | 1 | `RuntimeError: Ollama returned 404: {"error":"model 'qwen3.5:4b' not found"}` | Ollama is installed and serving at `http://127.0.0.1:11434`. `/api/tags` lists exactly one model, `qwen2.5-coder:7b`; `ollama show qwen3.5:4b` returns `Error: model 'qwen3.5:4b' not found`. The test requires `qwen3.5:4b`. |
| F. Live connector credentials absent | 4 | Oura: `FileNotFoundError: [Errno 2] No such file or directory: '<OPENJARVIS_HOME>\connectors\oura.json'`<br>Strava: `FileNotFoundError: [Errno 2] No such file or directory: '<OPENJARVIS_HOME>\connectors\strava.json'`<br>Spotify: `FileNotFoundError: [Errno 2] No such file or directory: '<OPENJARVIS_HOME>\connectors\spotify.json'`<br>Google Tasks: `ultron.connectors.google_auth.GoogleAuthError: No Google access token at <OPENJARVIS_HOME>\connectors\google_tasks.json; re-run the connector OAuth flow.` | The suite isolates `OPENJARVIS_HOME` to a temp directory. No `oura.json`, `strava.json`, `spotify.json` or `google_tasks.json` token exists there, and the real `~/.openjarvis/connectors` directory does not exist. These are live-credential tests. |
| G. Windows symlink privilege absent | 2 | `OSError: [WinError 1314] A required privilege is not held by the client` while the test creates its fixture directory symlink. | The account is not elevated (`IsUserAnAdmin() == 0`), and a plain `Path.symlink_to(..., target_is_directory=True)` in a temp directory raises the same `WinError 1314`. Windows requires `SeCreateSymbolicLinkPrivilege` or Developer Mode. See [Python `os.symlink`](https://docs.python.org/3/library/os.html#os.symlink) and [Windows Developer Mode](https://learn.microsoft.com/windows/apps/get-started/enable-your-device-for-development). |

## Per-failure proof: skills and Ollama

The skills tests no longer fail with a misleading "engine not registered"
message. A fixture-only change in `tests/skills/test_integration_live.py`
restores the Ollama engine and `simple` agent after the global registry reset.
The remaining failure is the external artifact:

| Test | Exact failing assertion or exception | Required external artifact | Observed state |
|---|---|---|---|
| `test_system_builder_discovers_skills` | `AssertionError: Should discover skills, got: []` | Installed skills under `~/.openjarvis/skills` | Directory does not exist. |
| `test_skill_catalog_in_system_prompt` | `AssertionError: assert 'research-and-summarize' in '<available_skills>\n</available_skills>'` | Installed `research-and-summarize` skill | Directory does not exist; catalog is empty. |
| `test_skill_tool_invocation_returns_content` | `AssertionError: code-explainer skill should exist` | Installed `code-explainer` skill | Directory does not exist; no such skill. |
| `test_agent_ask_with_skills_available` | `RuntimeError: Ollama returned 404: {"error":"model 'qwen3.5:4b' not found"}` | Ollama model `qwen3.5:4b` | Server is up; only `qwen2.5-coder:7b` is installed. |

## Per-failure proof: Windows POSIX mode tests

`secure_mkdir()` and `secure_create()` do call `os.chmod(path, 0o700)` and
`os.chmod(path, 0o600)`. On Windows those calls succeed but do not store POSIX
mode bits. The observed `stat.S_IMODE` values are:

| Test | Exact failing assertion | Observed |
|---|---|---|
| `TestSecureMkdir::test_creates_directory_with_700` | `assert 511 == 448` | `0o777`, required `0o700` |
| `TestSecureMkdir::test_existing_directory_gets_permission_fix` | `assert 511 == 448` | `0o777`, required `0o700` |
| `TestSecureCreate::test_creates_file_with_600` | `assert 438 == 384` | `0o666`, required `0o600` |
| `TestSecureCreate::test_existing_file_gets_permission_fix` | `assert 438 == 384` | `0o666`, required `0o600` |
| `TestSecureCreate::test_creates_parent_directory_with_700` | `assert 511 == 448` | `0o777`, required `0o700` |
| `tests/core/test_credentials.py::test_file_permissions` | `AssertionError: assert '0o666' == '0o600'` | `0o666`, required `0o600` |

This is not a failure to call `chmod`; the call is present in
`src/ultron/security/file_utils.py`. It is Windows' documented `chmod`
semantics.

## Per-failure proof: Windows symlink privilege

Both failures occur while the test creates its own fixture symlink, before the
conversion code runs:

| Test | Exact failing exception | Missing artifact |
|---|---|---|
| `test_force_replaces_symlink_without_touching_target` | `OSError: [WinError 1314] A required privilege is not held by the client: '<TMP>\target' -> '<TMP>\model-link'` | `SeCreateSymbolicLinkPrivilege` / Developer Mode |
| `test_convert_refuses_empty_directory_symlink_without_force` | `OSError: [WinError 1314] A required privilege is not held by the client: '<TMP>\empty-target' -> '<TMP>\model-link'` | `SeCreateSymbolicLinkPrivilege` / Developer Mode |

## Full node-ID list (76)

Each of the 76 is named exactly once. Counts match the cause table.

### A. Native extension (49)

```text
tests/cli/test_ask_context.py::test_get_memory_backend_returns_backend_even_when_empty
tests/cli/test_ask_context.py::test_get_memory_backend_returns_backend_with_docs
tests/cli/test_memory_cmd.py::test_memory_index_file
tests/cli/test_memory_cmd.py::test_memory_index_replaces_existing_source
tests/cli/test_memory_cmd.py::test_memory_search_no_results
tests/cli/test_memory_cmd.py::test_memory_search_returns_results
tests/cli/test_memory_cmd.py::test_memory_stats_shows_count
tests/core/test_rust_bridge.py::TestGetRustModule::test_returns_rust_module
tests/integration/test_integration_extended.py::TestMemoryPipeline::test_sqlite_index_and_retrieve
tests/memory/test_retrieval_quality.py::TestRetrievalQuality::test_exact_keyword_match[sqlite]
tests/memory/test_retrieval_quality.py::TestRetrievalQuality::test_multiple_relevant_results[sqlite]
tests/memory/test_retrieval_quality.py::TestRetrievalQuality::test_no_match_returns_empty_or_low[sqlite]
tests/memory/test_retrieval_quality.py::TestRetrievalQuality::test_query_with_stopwords[sqlite]
tests/memory/test_retrieval_quality.py::TestRetrievalQuality::test_ranking_order[sqlite]
tests/memory/test_retrieval_quality.py::TestRetrievalQuality::test_semantic_similarity[sqlite]
tests/memory/test_retrieval_quality.py::TestRetrievalQuality::test_source_preserved[sqlite]
tests/memory/test_retrieval_quality.py::TestRetrievalQuality::test_top_k_limiting[sqlite]
tests/memory/test_retrieval_quality.py::TestSQLiteRetrievalSpecifics::test_empty_query
tests/memory/test_retrieval_quality.py::TestSQLiteRetrievalSpecifics::test_fts5_keyword_matching
tests/memory/test_retrieval_quality.py::TestSQLiteRetrievalSpecifics::test_fts5_partial_match
tests/memory/test_retrieval_quality.py::TestSQLiteRetrievalSpecifics::test_retrieve_all_corpus_with_broad_query
tests/memory/test_retrieval_quality.py::TestSQLiteRetrievalSpecifics::test_score_nonzero_for_matches
tests/memory/test_retrieval_quality.py::TestSQLiteRetrievalSpecifics::test_single_word_query
tests/memory/test_retrieval_quality.py::TestSQLiteRetrievalSpecifics::test_whitespace_only_query
tests/memory/test_sqlite.py::test_clear
tests/memory/test_sqlite.py::test_count
tests/memory/test_sqlite.py::test_creates_tables_on_init
tests/memory/test_sqlite.py::test_delete_existing
tests/memory/test_sqlite.py::test_delete_nonexistent
tests/memory/test_sqlite.py::test_event_bus_integration_retrieve
tests/memory/test_sqlite.py::test_event_bus_integration_store
tests/memory/test_sqlite.py::test_retrieve_no_results
tests/memory/test_sqlite.py::test_retrieve_query_with_apostrophe
tests/memory/test_sqlite.py::test_retrieve_ranking_by_relevance
tests/memory/test_sqlite.py::test_retrieve_top_k_limit
tests/memory/test_sqlite.py::test_source_and_metadata_roundtrip
tests/memory/test_sqlite.py::test_store_and_retrieve
tests/memory/test_sqlite.py::test_store_returns_uuid
tests/memory/test_storage_suite.py::TestStorageSuiteCore::test_clear_all[sqlite]
tests/memory/test_storage_suite.py::TestStorageSuiteCore::test_delete_document[sqlite]
tests/memory/test_storage_suite.py::TestStorageSuiteCore::test_duplicate_content[sqlite]
tests/memory/test_storage_suite.py::TestStorageSuiteCore::test_empty_retrieve[sqlite]
tests/memory/test_storage_suite.py::TestStorageSuiteCore::test_large_document[sqlite]
tests/memory/test_storage_suite.py::TestStorageSuiteCore::test_metadata_roundtrip[sqlite]
tests/memory/test_storage_suite.py::TestStorageSuiteCore::test_retrieve_respects_top_k[sqlite]
tests/memory/test_storage_suite.py::TestStorageSuiteCore::test_store_and_retrieve[sqlite]
tests/memory/test_storage_suite.py::TestStorageSuiteCore::test_store_multiple_documents[sqlite]
tests/memory/test_storage_suite.py::TestStorageSuiteCore::test_store_returns_doc_id[sqlite]
tests/memory/test_storage_suite.py::TestStorageSuiteOptional::test_store_and_retrieve[hybrid]
```

### B. Windows POSIX mode bits (6)

```text
tests/core/test_credentials.py::test_file_permissions
tests/security/test_file_permissions.py::TestSecureCreate::test_creates_file_with_600
tests/security/test_file_permissions.py::TestSecureCreate::test_creates_parent_directory_with_700
tests/security/test_file_permissions.py::TestSecureCreate::test_existing_file_gets_permission_fix
tests/security/test_file_permissions.py::TestSecureMkdir::test_creates_directory_with_700
tests/security/test_file_permissions.py::TestSecureMkdir::test_existing_directory_gets_permission_fix
```

### C. POSIX-only sandbox API (7)

```text
tests/security/test_subprocess_sandbox.py::TestKillProcessTree::test_no_crash_on_nonexistent_pid
tests/security/test_subprocess_sandbox.py::TestRunSandboxed::test_env_isolation
tests/security/test_subprocess_sandbox.py::TestRunSandboxed::test_non_zero_exit_code
tests/security/test_subprocess_sandbox.py::TestRunSandboxed::test_output_truncation
tests/security/test_subprocess_sandbox.py::TestRunSandboxed::test_simple_echo
tests/security/test_subprocess_sandbox.py::TestRunSandboxed::test_timeout_kills_process
tests/security/test_subprocess_sandbox.py::TestRunSandboxed::test_working_dir
```

### D. Missing gemma.cpp model (4)

```text
tests/engine/test_gemma_cpp.py::TestGemmaCppLive::test_prepare_and_close_lifecycle
tests/engine/test_gemma_cpp.py::TestGemmaCppLive::test_real_inference_produces_output
tests/engine/test_gemma_cpp.py::TestGemmaCppLive::test_stream_yields_content
tests/engine/test_gemma_cpp.py::TestGemmaCppLive::test_token_counts_are_positive
```

### E1. No installed skills (3)

```text
tests/skills/test_integration_live.py::TestSkillSystemIntegration::test_skill_catalog_in_system_prompt
tests/skills/test_integration_live.py::TestSkillSystemIntegration::test_skill_tool_invocation_returns_content
tests/skills/test_integration_live.py::TestSkillSystemIntegration::test_system_builder_discovers_skills
```

### E2. Missing Ollama model (1)

```text
tests/skills/test_integration_live.py::TestSkillSystemIntegration::test_agent_ask_with_skills_available
```

### F. Missing connector credentials (4)

```text
tests/connectors/test_new_connectors_live.py::TestGoogleTasksLive::test_sync_returns_documents
tests/connectors/test_new_connectors_live.py::TestOuraLive::test_sync_returns_documents
tests/connectors/test_new_connectors_live.py::TestSpotifyLive::test_sync_returns_documents
tests/connectors/test_new_connectors_live.py::TestStravaLive::test_sync_returns_documents
```

### G. Windows symlink privilege (2)

```text
tests/cli/test_model_convert.py::TestModelConvert::test_convert_refuses_empty_directory_symlink_without_force
tests/cli/test_model_convert.py::TestModelConvert::test_force_replaces_symlink_without_touching_target
```

## Reproduction

```bash
# full tree, after the changes in this pass
./.venv/Scripts/python.exe -u -m pytest -q -rf --tb=line -p no:randomly

# whole-tree lint
./.venv/Scripts/ruff.exe check .
```

The 76 node IDs above are the complete remaining set. The 289 focused
worker/broker/approval tests pass on the final rerun, and the 4 public-API
worker-protocol E2E tests pass; no remaining failure is in those suites. One
known timing test (`test_a_hanging_provider_cancel_is_bounded`) failed once in
an earlier focused run under load, then passed alone and on the 289-test rerun;
the full suite passed it.
