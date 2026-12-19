# Engineering repair notes — 2026-12-19

## User-visible playback contract

- A user can type a song title; a YouTube URL is not required.
- `ش ي <title>` searches YouTube by title and plays a usable result.
- If no YouTube result can be played after bounded candidate retries, search SoundCloud by title.
- `ش س <title>` is SoundCloud-only. It must never call YouTube or Piped, including after an extraction or playback failure.
- Direct YouTube URLs remain supported. YouTube cookies are reserved for direct URL requests, not title searches.
- Preserve the existing short commands, queue/player UI, join sound, temporary voice rooms, voice statistics, and Render health/retry process.

## Confirmed code defects on main at b13b0151ede2a77d95fcd2d5558e29cd1f52de37

1. **Cookie isolation was not actually enforced at stream resolution.** `resolve_youtube_stream` selected `COOKIE_YTDL_OPTIONS` whenever cookies existed, even for a track found by title. The comment and search path said direct links only, but the final stream resolver ignored that distinction.
2. **SoundCloud-only was not carried into the queued track.** `find_track(..., soundcloud_only=True)` queried SoundCloud, but did not mark the returned track. If its stream extraction failed, `play_next` could call the generic fallback search, which tries YouTube first. This violated the explicit `ش س` contract.
3. **YouTube title search asked for one result only.** `build_queries` used `ytsearch1:`; a failed first result could cause SoundCloud fallback while other YouTube matches were never attempted.
4. **Title fallback could attach cookies to YouTube title searches.** `find_named_fallback` set `use_youtube_cookies=True` for its YouTube search branch, although cookies are meant only for direct URLs.
5. **CI could silently skip playback tests.** The workflow installed only discord.py. Tests importing `main` skip when yt-dlp or Flask is absent, so a green run could omit the core playback tests.

## Runtime evidence reviewed

- Render service is the free web service `my-discord-bot.`, configured to deploy from `main`. Work is isolated on `audit/repair-name-search-and-playback`; do not merge or deploy without user approval.
- Free plan limits observed: 0.15 vCPU and 512 MiB memory.
- Render logs recorded a self-test memory peak of 484 MiB. A concurrent process sample showed Deno about 259 MiB and Python about 223 MiB. This is dangerously close to the 512 MiB limit. Do not add more persistent processes or parallel extraction attempts.
- One YouTube item needed the `web_embedded` stage after `default` returned `Requested format is not available`; total resolution reached about 93 seconds. The default stage succeeds for other videos in roughly 19–27 seconds. This is not a uniformly fast path.
- Logs contain an FFmpeg process exit code of -9. The reason is not established by that line alone; do not label it OOM without correlating the matching Render event/metrics.
- DAVE diagnostics include both `ready=False` and later `ready=True`. A ready=True log is not proof that the user heard audio. Real listener confirmation is still required.
- A five-second FFmpeg fetch completed with return code 0 in the self-test. This proves the media URL could be fetched by FFmpeg, not that Discord listeners heard it.
- Render has the `YT_SELFTEST_QUERY` environment key and logs show startup self-tests were running. The branch now requires a separate `YT_SELFTEST_ENABLE=1` opt-in so a leftover query cannot consume CPU/RAM on every restart.
- README previously told the user to attach a persistent `/data` volume without distinguishing Render Free. The instructions now state that the free plan has no persistent disk and state files may be lost on restart/deploy.
- `start.sh` starts the PO Token provider unless `DISABLE_POT_SERVER=1`. The Render environment contains that variable name, but the value was not exposed by the read-only audit. Deno process memory was observed; its exact role in each sample is not conclusively separated between the provider and yt-dlp JS runtime.
- Cookie contents and Discord credentials were not read or copied into this note.

## CI history

- First GitHub Actions run installed all application requirements and executed the full test suite (72 tests; no playback-test skips). It caught one regression in the new candidate-normalization path: normalized candidates stored the URL under `webpage`, while the common selection code initially read only yt-dlp's original URL keys. That lookup was corrected in the next branch commit. The candidate URL normalization fix and the self-test opt-in change were both included in the code-changing commit tested by GitHub Actions. That run passed all 73 unit tests, Python compilation, startup-script syntax validation, and the Docker image build. A later README-only formatting correction does not change runtime code.

## Changes prepared on this branch

- Expand title search to up to three YouTube matches and retain remaining candidates for bounded retries.
- Retry up to two remaining YouTube title matches after extraction or playback failure before falling back to SoundCloud; skip those retries immediately after a YouTube bot-check pause.
- Mark SoundCloud-only tracks and keep their fallback search on SoundCloud.
- Apply YouTube cookies only to tracks explicitly marked as direct YouTube URL requests.
- Remove cookie use from title-based fallback searches.
- Install the full application requirements in CI so core tests are not silently skipped for missing yt-dlp/Flask.
- Make the heavy startup self-test explicitly opt-in with `YT_SELFTEST_ENABLE=1`.

## Not yet proven / remaining checks

- This sandbox cannot reach Discord or YouTube, so it cannot prove live extraction or audibility.
- Verify Render event history for the FFmpeg -9 event before attributing it to OOM.
- Run GitHub Actions on this branch and inspect failures; then run the full test suite in a Python 3.12 environment with requirements installed.
- Confirm the PO Token provider's actual Render setting before changing it. Do not change Render environment variables in this repair branch.
- Test a real YouTube title, a YouTube title whose first result is unavailable, a SoundCloud-only title, a direct YouTube URL, and audible playback in a Discord voice channel.
- Do not merge, deploy, or change Render settings until the user explicitly approves after reviewing the diff and test results.
