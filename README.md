# lastfm-clean

Find duplicate Last.fm scrobbles from the past seven days in your Mac's Terminal. Preview the pairs, keep the first play in each streak, and choose which later plays to remove.

**The default command scans and asks before deleting anything.** A repeated song can be intentional. Check the artist, track and time gap before approving a deletion.

## Getting started

You'll need macOS, Python 3.12 or newer, a Last.fm account and a [Last.fm API key](https://www.last.fm/api/account/create).

From the downloaded project folder, run

```sh
sh install.sh
```

This installs the Python packages in a local virtual environment, downloads Chromium for Playwright and creates a private `.env` if one doesn't exist. To select a particular Python version, use a command like `PYTHON=python3.14 sh install.sh`.

Edit `.env` in a text editor and fill in the first two values.

```dotenv
LASTFM_USERNAME=your_username
LASTFM_API_KEY=your_api_key
LASTFM_DEFAULT_MODE=delete-safe
```

Keep this file private. You can also set these values as environment variables, which take precedence. No Last.fm password or API shared secret is needed in the file.

To preview the results without any prompts, run

```sh
./lastfm-clean --dry-run
```

The launcher selects the local virtual environment automatically. Here's an example pair from a fictional scan.

```text
HIGH CONFIDENCE: 1

[1] Example Band — Northbound
First retained: Mar 10 2025 09:12:00 AM PDT (ID 41)
Delete proposed: Mar 10 2025 09:12:24 AM PDT (ID 42)
Gap to preceding match: 0m 24s
```

## Removing duplicates

1. Run `./lastfm-clean --login`. Sign in manually in the visible Chromium window and follow the Terminal prompts. Use the English version of Last.fm.
2. Run `./lastfm-clean --check-browser` to verify high-confidence targets without deleting anything.
3. Run `./lastfm-clean` (equivalent to `./lastfm-clean --delete-safe`). Review the list and type `y` to approve the high-confidence batch. Press Enter to decline. Leave the browser alone while it works.

If any review candidates remain, the tool offers to walk through them individually. You can also use `./lastfm-clean --review` to go straight to those candidates. Choose `y` for each deletion you want. Enter, `n` or `skip` skips that entry. **Choosing `quit` ends selection and processes earlier yes answers.** Use Ctrl-C during selection to cancel the review batch.

For report-only scans, use `--dry-run` or set `LASTFM_DEFAULT_MODE=dry-run` in `.env`. Explicit command-line modes take precedence.

## What gets flagged

- Adjacent plays with matching artist and title at most ten minutes apart are high confidence. Longer gaps go to review. The first play in a streak is kept.
- Comparisons ignore case, surrounding whitespace and equivalent Unicode spellings. Punctuation and remix names matter. Album names are not required to match for adjacent pairs.
- The report highlights tightly timed interleaved track pairs. Matching repeated sequences of 3–50 tracks go to review because an album replay may be intentional.
- Identical timestamps for the same artist and title require manual handling. Selecting an ambiguous identity stops the batch.

## Verification and recovery

The scanner reads [user.getRecentTracks](https://www.last.fm/api/show/user.getRecentTracks) over a fixed 168-hour window and ignores now-playing entries. Playwright uses Last.fm's visible website controls for deletion. This is an unofficial tool and changes to the site can stop a run.

The tool checks the batch before acting, rechecks each target and retained original, then verifies the result through both the website and the API. Track spelling redirects can trigger a slower search of your main library. Page visits are paced, and rate limits can cause pauses. The tool retries reads only.

The default limit is 100 deletions across both stages. Use `--max-delete 200` to raise it. A stage exceeding the remaining allowance stops before it starts. Earlier successful deletions remain in effect.

**An unverified attempt may have succeeded.** Check your Last.fm history and audit before trying again. Deletion has no automatic undo.

| Local path | Contents |
| --- | --- |
| `~/.lastfm-clean/logs/*-history.json` | Listening history saved before processing, with IDs local to that scan |
| `~/.lastfm-clean/logs/*-audit.json` | Candidates, actions, skipped items, verification results and errors |
| `~/.lastfm-clean/browser-profile/` | Saved browser session, including private cookies |

Keep these files private. Use `--data-dir PATH` to change where the logs and profile live, or `--env-file PATH` for a different configuration. Run `./lastfm-clean --help` for all options.

## Tests

After installation, run the full suite with

```sh
LASTFM_RUN_BROWSER_TESTS=1 .venv/bin/python -m unittest discover -s tests -v
```

The tests use simulated API responses and isolated browser pages. They need no account or credentials.

## License

[MIT](LICENSE)
