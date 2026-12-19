# Comprehensive playback repair plan — 2026-12-19

## Scope and safety

Repository: ix9y3r-hue/my-discord-bot  
Base: main at f115a820df24bbbaec4ed7362bca9180657b9e13  
Work branch: repair/comprehensive-playback-20261219

Preserve all Arabic commands, slash commands, component custom IDs, player/queue UI, join sound, temp voice, voice statistics, and current YouTube-primary / SoundCloud-fallback contract. `ش س` must remain SoundCloud-only. Do not expose secrets, cookie values, authorization headers, or signed media URLs. Do not change Render environment variables or production deployment as part of this branch until the complete test review is ready.

## Parallel specialist workstreams

These are separate review workstreams performed against the same repository snapshot; they are not independent external agents.

1. **Playback performance** — trace command-to-search, search-to-resolve, resolve-to-FFmpeg, and first audio packet. Find repeated network work and avoidable sequential waits.
2. **YouTube extraction and authentication** — validate yt-dlp client stages, bot-check behavior, cookie policy/rotation, Piped handoff, and signed URL lifetime.
3. **FFmpeg and Discord voice** — validate stream headers, FFmpeg lifecycle/exit codes/stderr, DAVE state, voice handshake, and actual audibility.
4. **SoundCloud and fallback correctness** — prove SoundCloud-only isolation, extraction timeouts, fallback bounds, and queue advancement.
5. **Runtime, memory, and deployment** — review 512 MiB/0.15 vCPU budget, Deno/PO token footprint, startup process count, Render Free persistence, CI and Docker reproducibility.
6. **Independent integration review** — review diffs and tests for feature regressions, secret leakage, unbounded retries, and mismatched documentation.

## Confirmed production evidence reviewed

- Render build/deploy for commit f115a820df24bbbaec4ed7362bca9180657b9e13 succeeded on 2026-12-19.
- Cookie monitor reported `valid`; cookiejar diagnostics reported 18 YouTube cookies and authenticated=True. This establishes local cookie structure/status, not immunity from YouTube IP checks.
- The tested title search took about 1,003 ms.
- YouTube returned a bot-check for video UUXNCAo-dmE.
- Cookie retry then took 24,342 ms. yt-dlp extraction alone took 23,193 ms; format selection took another 200 ms; local file download completed quickly. Thus the observed long wait is overwhelmingly in YouTube extraction/authentication, not title search.
- DAVE later reported ready=True and Discord voice connection was established. Neither is proof a human heard audio.
- FFmpeg process 98 exited with -9 immediately after the voice connection. The log alone does not establish why it was killed or whether it was the join sound or track audio; correlate process identity and Render memory/event evidence before attributing it to OOM.
- Render memory samples for the new instance rose from roughly 118 MB to 275 MB around 14:59 UTC. These samples are not a full-resolution peak and do not identify which process caused the increase.
- `DISABLE_POT_SERVER=1` was active in the observed deployment. The PO Token server was not running. Deno remains configured as yt-dlp's JS runtime.
- Current CI workflow installs requirements, compiles modules, runs unit tests, validates start.sh, and builds Docker. The recorded Python tests workflow for the base commit succeeded.

## Confirmed code-level observations

- Search uses `ytsearch3`, and measured search latency in the reviewed run was about one second.
- Playback resolution is serialized; the current helper correctly retains the lock while a timed-out worker thread is still running and fails subsequent attempts quickly rather than overlapping heavy yt-dlp work.
- The resolver tries configured YouTube client stages serially. It does cookie retries only after bot-check for title searches; direct URL and explicit local-download paths can use cookies initially.
- On title bot-check, cookie retry currently calls `download_youtube_audio(..., force_download=True)`, forcing a local file. This needs a controlled A/B test before changing because the direct signed URL may or may not remain usable after cookie-authenticated extraction.
- `download_youtube_audio` performs one extraction and then format processing. It returns a direct URL when possible; otherwise it downloads a local file.
- FFmpeg exit handling currently accepts return_code=None as playback success. This can classify an early-terminated/unknown FFmpeg process as successful. The FFmpeg wrapper retains exit code but does not retain bounded stderr diagnostics.
- SoundCloud stream extraction path and its timeout behavior require focused tests; current playback path uses the generic extractor.
- `render.yaml` still describes Starter plus a persistent disk, while the live user requirement is Render Free. Do not use this Blueprint to recreate/update the live service as-is.

## Implementation sequence

### Phase A — baseline and tests
- Add structured stage timings with correlation IDs that never contain secrets or signed URLs.
- Add deterministic tests for each stage, bot-check, cookie retry, fallback, FFmpeg return codes, and SoundCloud-only routing.
- Capture baseline p50/p95 from actual request logs, not unit-test timings.

### Phase B — remove avoidable latency
- A/B test cookie-authenticated direct-stream resolution versus forced local download; retain local download only as a bounded recovery path if direct FFmpeg access fails.
- Verify whether the explicit second player-client stage is materially useful for the user's common tracks; do not remove it without coverage for unavailable formats.
- Add a bounded in-memory title-search result cache with normalized query keys, short TTL, and no cross-user private data.
- Reuse valid cached stream metadata only within its TTL; evict immediately on FFmpeg/HTTP failure.
- Ensure no redundant extraction occurs between search, queue insertion, and play.

### Phase C — playback correctness
- Capture only sanitized FFmpeg stderr tail (bounded bytes, redacted URL/header material) and distinguish process spawn failure, HTTP failure, decode failure, and process termination.
- Tighten playback success criteria so unknown/early FFmpeg termination is not silently counted as success; account for short tracks and explicit stop/skip.
- Add SoundCloud extraction timeout and verify headers/format/voice pipeline independently.
- Preserve bounded retries and strict SoundCloud-only behavior.

### Phase D — resource and deployment hardening
- Measure peak RSS under one active extraction and one voice stream; do not parallelize yt-dlp on the 512 MiB instance.
- Remove duplicate/unnecessary build/runtime dependencies only when proven safe.
- Correct Render Free documentation/config drift without applying an incompatible Blueprint to production.
- Keep one bot process and the independent health endpoint; preserve 429 backoff.

### Phase E — release gates
- All unit tests pass with full runtime dependencies installed (no silent skips).
- Python compilation, shell syntax, Docker build pass.
- Static checks verify Arabic command strings and custom IDs are unchanged.
- Integration test matrix covers title search, direct YouTube URL, bot-check + cookie retry, YouTube candidate fallback, Piped failure, SoundCloud-only, SoundCloud fallback, repeat/queue/skip, and FFmpeg failures.
- Production success requires a human listener to confirm audible playback. A green deploy, a valid cookie check, FFmpeg URL fetch, or DAVE ready=True is insufficient.

## Performance expectations

Do not promise a fixed 3–7 second start time on Render Free. The observed YouTube extraction alone took about 23 seconds after a bot-check, while search took about one second. Software changes can remove avoidable work and improve cache-hit latency, but cannot force YouTube to serve the shared Render IP quickly or bypass platform-side bot checks. Report measured p50/p95 separately for cache hit, normal extraction, cookie retry, and fallback.
