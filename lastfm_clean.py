#!/usr/bin/env python3
"""Conservative Last.fm duplicate scanner. By default, review candidates and confirm before deletion."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import re
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys
import time
import unicodedata
from urllib.parse import quote, quote_plus, urlencode, urlsplit, urljoin, unquote, parse_qs
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import uuid

UTC = timezone.utc
API_URL = 'https://ws.audioscrobbler.com/2.0/'



class CleanError(Exception):
    """Safe, secret-free error suitable for terminal and audit output."""


class TrackPageRedirect(CleanError):
    """A same-account track-page redirect requires an independent library lookup."""


def normalize(value: str) -> str:
    return unicodedata.normalize('NFC', value.strip()).casefold()


@dataclass(frozen=True)
class Scrobble:
    id: int
    artist: str
    track: str
    album: str
    timestamp: datetime

    @property
    def key(self) -> tuple[str, str]:
        return normalize(self.artist), normalize(self.track)

    @property
    def identity(self) -> tuple[str, str, datetime]:
        return *self.key, self.timestamp


@dataclass(frozen=True)
class Candidate:
    keep_id: int
    delete_id: int
    confidence: str
    reason: str
    gap_seconds: int


@dataclass(frozen=True)
class AlbumRun:
    artist: str
    album: str
    matching_tracks: int
    offsets_seconds: tuple[int, ...]
    keep_ids: tuple[int, ...]
    delete_ids: tuple[int, ...]
    confidence: str


def text_field(value: object) -> str:
    if isinstance(value, dict):
        value = value.get('#text', '')
    if not isinstance(value, str):
        raise CleanError('Invalid text field in API response; scan aborted.')
    return value


def fetch_scrobbles(username: str, api_key: str, start: datetime,
                     end: datetime, session=None) -> list[Scrobble]:
    """Fetch a fixed UTC interval; reject pagination drift instead of guessing."""
    import requests
    owned = session is None
    session = session or requests.Session()
    rows: list[Scrobble] = []
    baseline = None
    page = 1
    try:
        while True:
            params = {'method': 'user.getRecentTracks', 'user': username,
                      'api_key': api_key, 'format': 'json', 'limit': 200,
                      'page': page, 'from': int(start.timestamp()) - 1,
                      'to': int(end.timestamp()) + 1}
            print(f'Fetching Last.fm page {page}...', file=sys.stderr, flush=True)
            for attempt in range(3):
                try:
                    response = session.get(API_URL, params=params, timeout=(10, 30))
                except requests.RequestException:
                    if attempt < 2:
                        print('Network request failed; retrying...', file=sys.stderr, flush=True)
                        time.sleep(2 ** attempt)
                        continue
                    raise CleanError('Last.fm network request failed after three attempts.') from None
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < 2:
                        time.sleep(2 ** attempt)
                        continue
                if response.status_code != 200:
                    raise CleanError(f'Last.fm returned HTTP {response.status_code}.')
                try:
                    data = response.json()
                except ValueError:
                    raise CleanError('Last.fm returned invalid JSON.') from None
                if not isinstance(data, dict):
                    raise CleanError('Last.fm returned an unexpected response.')
                if 'error' in data:
                    # Do not echo service messages or request URLs containing credentials.
                    raise CleanError('Last.fm reported an API error; check config and service availability.')
                break
            try:
                recent = data['recenttracks']
                attrs = recent['@attr']
                pages, total = int(attrs['totalPages']), int(attrs['total'])
                if int(attrs['page']) != page or pages < 0 or total < 0:
                    raise ValueError
                state = (pages, total)
                if baseline is not None and state != baseline:
                    raise CleanError('History changed during pagination; rerun the scan.')
                baseline = state
                tracks = recent['track']
                if isinstance(tracks, dict):
                    tracks = [tracks]
                if not isinstance(tracks, list):
                    raise ValueError
                for row in tracks:
                    if row.get('@attr', {}).get('nowplaying') == 'true':
                        continue
                    if 'date' not in row:
                        raise CleanError('Completed API entry has no timestamp; scan aborted.')
                    stamp = datetime.fromtimestamp(int(row['date']['uts']), UTC)
                    artist, track = text_field(row['artist']), text_field(row['name'])
                    if not artist.strip() or not track.strip():
                        raise ValueError
                    rows.append(Scrobble(len(rows), artist, track,
                                          text_field(row.get('album', '')), stamp))
            except (KeyError, TypeError, ValueError, OverflowError, AttributeError):
                raise CleanError('Malformed Last.fm history or pagination; scan aborted.') from None
            if page >= pages:
                break
            if not tracks:
                raise CleanError('Empty API page before end of history; scan aborted.')
            page += 1
        if len(rows) != baseline[1]:
            raise CleanError('API history count differs from pagination total; rerun the scan.')
        # Keep equal-timestamp occurrences separate: their identity is ambiguous, not disposable.
        rows = sorted((r for r in rows if start <= r.timestamp <= end), key=lambda r: r.timestamp)
        return [Scrobble(i, r.artist, r.track, r.album, r.timestamp) for i, r in enumerate(rows)]
    finally:
        if owned:
            session.close()


def detect_duplicates(rows: list[Scrobble]) -> tuple[list[Candidate], list[AlbumRun]]:
    rows = sorted(rows, key=lambda r: (r.timestamp, r.id))
    identities = Counter(r.identity for r in rows)
    candidates: dict[int, Candidate] = {}
    runs: list[AlbumRun] = []
    groups: list[list[Scrobble]] = []
    for row in rows:
        if groups and row.key == groups[-1][0].key:
            groups[-1].append(row)
        else:
            groups.append([row])
    for group in groups:
        for previous, current in zip(group, group[1:]):
            gap = int((current.timestamp - previous.timestamp).total_seconds())
            ambiguous = identities[current.identity] > 1 or identities[group[0].identity] > 1
            confidence = 'HIGH' if gap <= 600 and not ambiguous else 'REVIEW'
            reason = 'Adjacent same artist/title; retain first in streak'
            if ambiguous:
                reason += '; equal-timestamp identity cannot be uniquely targeted'
            candidates[current.id] = Candidate(group[0].id, current.id, confidence, reason, gap)

    # Interleaved A A B B C C: common dual-scrobbler album duplication.
    pending: list[list[Scrobble]] = []
    def finish_run() -> None:
        if len(pending) >= 3 and len({g[0].key for g in pending}) >= 3:
            first = [g[0] for g in pending]
            second = [g[1] for g in pending]
            offsets = tuple(int((b.timestamp-a.timestamp).total_seconds()) for a,b in zip(first,second))
            confidence = 'HIGH' if all(candidates[r.id].confidence == 'HIGH' for r in second) else 'REVIEW'
            runs.append(AlbumRun(first[0].artist, first[0].album, len(first), offsets,
                                 tuple(r.id for r in first), tuple(r.id for r in second), confidence))
        pending.clear()
    for group in groups:
        offset = int((group[-1].timestamp-group[0].timestamp).total_seconds())
        eligible = len(group) == 2 and 0 <= offset <= 10
        compatible = not pending or (
            normalize(group[0].artist) == normalize(pending[0][0].artist)
            and normalize(group[0].album) == normalize(pending[0][0].album)
            and group[0].timestamp-pending[-1][-1].timestamp <= timedelta(minutes=20)
            and abs(offset-int((pending[0][1].timestamp-pending[0][0].timestamp).total_seconds())) <= 2)
        if not eligible or not compatible:
            finish_run()
        if eligible:
            pending.append(group)
    finish_run()

    # Contiguous A B C A B C runs: regular album replays are ambiguous.
    # Deliberately bounded to 50 tracks; never promote these to safe deletion.
    i = 0
    while i < len(rows):
        found = False
        for size in range(min(50, (len(rows)-i)//2), 2, -1):
            first, second = rows[i:i+size], rows[i+size:i+2*size]
            if [r.key for r in first] != [r.key for r in second] or len({r.key for r in first}) < 3:
                continue
            if len({normalize(r.artist) for r in first+second}) != 1:
                continue
            if len({normalize(r.album) for r in first+second}) != 1:
                continue
            offsets = tuple(int((b.timestamp-a.timestamp).total_seconds()) for a,b in zip(first,second))
            if min(offsets) <= 0 or max(offsets)-min(offsets) > 2:
                continue
            if any(r.id in candidates for r in first+second):
                continue
            runs.append(AlbumRun(first[0].artist, first[0].album, size, offsets,
                                 tuple(r.id for r in first), tuple(r.id for r in second), 'REVIEW'))
            for a,b,offset in zip(first,second,offsets):
                candidates[b.id] = Candidate(a.id,b.id,'REVIEW',
                    'Repeated sequence with consistent offsets; may be intentional album replay',offset)
            i += 2*size
            found = True
            break
        if not found:
            i += 1
    return sorted(candidates.values(), key=lambda c: c.delete_id), runs


def validate_queue(queue: list[Candidate], rows: list[Scrobble], start: datetime,
                   end: datetime, maximum: int, safe_only: bool) -> list[Candidate]:
    queue = list({c.delete_id: c for c in queue}.values())
    if len(queue) > maximum:
        raise CleanError(f'{len(queue)} proposed deletions exceed --max-delete {maximum}; nothing deleted.')
    by_id = {r.id:r for r in rows}
    targets = {c.delete_id for c in queue}
    counts = Counter(r.identity for r in rows)
    for c in queue:
        if c.keep_id in targets or c.keep_id == c.delete_id:
            raise CleanError('Queue would delete a retained original; nothing deleted.')
        if c.keep_id not in by_id or c.delete_id not in by_id:
            raise CleanError('Queue references unknown history; nothing deleted.')
        a,b = by_id[c.keep_id],by_id[c.delete_id]
        if not start <= a.timestamp <= b.timestamp <= end or a.key != b.key:
            raise CleanError('Queue does not match the scan window or original track; nothing deleted.')
        if counts[a.identity] != 1 or counts[b.identity] != 1:
            raise CleanError('Scrobble timestamp identity is ambiguous; nothing deleted.')
        if safe_only and c.confidence != 'HIGH':
            raise CleanError('Review candidate in safe queue; nothing deleted.')
    return queue


def json_default(value):
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError('Unsupported audit value')


def save_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix('.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as output:
        json.dump(value, output, indent=2, ensure_ascii=False, default=json_default)
        output.write('\n')
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)


def display_time(stamp: datetime) -> str:
    return stamp.astimezone().strftime('%b %d %Y %I:%M:%S %p %Z')


def show_candidate(c: Candidate, rows: list[Scrobble], number: int) -> None:
    by_id = {r.id:r for r in rows}
    original, target = by_id[c.keep_id],by_id[c.delete_id]
    print(f'\n[{number}] {target.artist} — {target.track}')
    print(f'First retained: {display_time(original.timestamp)} (ID {original.id})')
    print(f'Delete proposed: {display_time(target.timestamp)} (ID {target.id})')
    print(f'Gap to preceding match: {c.gap_seconds//60}m {c.gap_seconds%60}s')
    print(c.reason)


@dataclass(frozen=True)
class WebsiteEntry:
    artist: str
    track: str
    timestamp: datetime
    page_url: str
    row_index: int

    @property
    def identity(self) -> tuple[str, str, datetime]:
        return normalize(self.artist), normalize(self.track), self.timestamp


def require_snapshot(entries: list[WebsiteEntry], expected: list[Scrobble]) -> None:
    actual = Counter(entry.identity for entry in entries)
    wanted = Counter(row.identity for row in expected)
    if actual != wanted:
        raise CleanError('Website history differs from the API backup; aborting rather than guessing.')
    if any(count != 1 for count in actual.values()):
        raise CleanError('Website contains ambiguous equal-timestamp entries; manual review required.')


class BrowserDeletion:
    """Use the visible site's own buttons; never construct or call a deletion API."""

    def __init__(self, page, username: str, start: datetime, end: datetime):
        self.page = page
        self.username = username
        self.start = start
        self.end = end
        self.unexpected_dialog = False
        self.navigation_interval = 6.0
        self.rate_limit_delays = (30, 60, 120)
        self.last_navigation_started = None
        self.library_fallback_tracks: set[tuple[str, str]] = set()
        self.library_locations: dict[tuple[str, str], list[WebsiteEntry]] = {}
        page.on('dialog', self.dismiss_dialog)

    def dismiss_dialog(self, dialog) -> None:
        self.unexpected_dialog = True
        dialog.dismiss()

    def track_url(self, row: Scrobble) -> str:
        # Public library UI route observed on "Go to track in library" links.
        path = (f'https://www.last.fm/user/{quote(self.username, safe="")}/library/music/'
                f'{quote_plus(row.artist, safe="")}/_/{quote_plus(row.track, safe="")}')
        return path + '?' + urlencode({
            'from': (self.start-timedelta(days=1)).date().isoformat(),
            'to': (self.end+timedelta(days=1)).date().isoformat()})

    def check_account(self) -> None:
        account = self.page.locator('a[aria-controls="auth-dropdown"]')
        if account.count() != 1:
            raise CleanError('Authenticated account not found. Run --login and then retry.')
        href = account.get_attribute('href') or ''
        if unquote(urlsplit(href).path).rstrip('/') != '/user/'+self.username:
            raise CleanError('Browser is signed into a different Last.fm account; aborting.')
        if self.unexpected_dialog:
            raise CleanError('Unexpected browser confirmation was dismissed; aborting.')

    def pace_navigation(self) -> None:
        if self.last_navigation_started is not None:
            delay = self.navigation_interval - (time.monotonic() - self.last_navigation_started)
            if delay > 0:
                time.sleep(delay)
        self.last_navigation_started = time.monotonic()

    def navigate(self, url: str) -> None:
        expected = urlsplit(url)
        if expected.scheme != 'https' or expected.netloc != 'www.last.fm':
            raise CleanError('Unexpected website URL; aborting.')
        for attempt in range(len(self.rate_limit_delays) + 1):
            self.pace_navigation()
            response = self.page.goto(url, wait_until='domcontentloaded', timeout=45000)
            if response is None:
                raise CleanError('Last.fm library page failed to load; aborting.')
            actual = urlsplit(self.page.url)
            if actual.netloc != expected.netloc or actual.scheme != 'https':
                raise CleanError('Unexpected website redirect; aborting.')
            if parse_qs(actual.query) != parse_qs(expected.query):
                raise CleanError('Website changed the requested history range; aborting.')
            if actual.path != expected.path:
                track_prefix = f'/user/{quote(self.username, safe="")}/library/music/'
                if expected.path.startswith(track_prefix) and actual.path.startswith(track_prefix):
                    raise TrackPageRedirect('Last.fm redirected the track spelling; checking the main library instead.')
                raise CleanError('Unexpected website redirect; aborting.')
            # Last.fm also serves its throttle notice with HTTP 200 and no scrobble table.
            body = self.page.locator('body').inner_text().replace('’', "'")
            throttled = response.status == 429 or "You're requesting too many pages" in body
            if throttled:
                if attempt == len(self.rate_limit_delays):
                    raise CleanError('Last.fm is rate-limiting page requests. Batch stopped after read-only retries. '
                                     'Wait a few minutes, then run --check-browser. Check the audit for any prior deletion attempts.')
                delay = self.rate_limit_delays[attempt]
                print(f'Last.fm is limiting page requests; waiting {delay}s before retrying this page '
                      f'({attempt+1}/{len(self.rate_limit_delays)}). No delete action will be repeated.', flush=True)
                time.sleep(delay)
                continue
            if response.status != 200:
                raise CleanError(f'Last.fm library page returned HTTP {response.status}; aborting.')
            self.check_account()
            if actual.path == f'/user/{quote(self.username, safe="")}/library':
                # The main library has separate tables for each day on a page.
                tables = self.page.locator('table').filter(has=self.page.locator('tr[data-scrobble-row]'))
                valid = tables.count() > 0 and all(
                    table.get_by_role('columnheader', name='Timestamp', exact=True).count() == 1
                    for table in tables.all())
            else:
                valid = self.page.get_by_role('columnheader', name='Timestamp', exact=True).count() == 1
            if not valid:
                raise CleanError('Scrobble table layout is not recognized; aborting.')
            return

    def read_entry(self, row, index: int) -> WebsiteEntry:
        button = row.get_by_role('button', name='Delete scrobble', exact=True, include_hidden=True)
        if button.count() != 1:
            raise CleanError('A scrobble has no unique Delete scrobble button; aborting.')
        # Read only identity fields belonging to the actual button's DOM form.
        # Never read credentials, cookies, CSRF tokens, or form endpoints.
        fields = button.evaluate('''e => e.form ? {
            method: e.form.method,
            fields: Array.from(e.form.elements)
                .filter(x => ['artist_name','track_name','timestamp'].includes(x.name))
                .map(x => [x.name, x.value])
        } : null''')
        if not fields or fields['method'].lower() != 'post':
            raise CleanError('Deletion form layout changed; aborting.')
        pairs = fields['fields']
        if len(pairs) != 3 or {p[0] for p in pairs} != {'artist_name','track_name','timestamp'}:
            raise CleanError('Deletion form identity is incomplete or ambiguous; aborting.')
        values = dict(pairs)
        try:
            timestamp = datetime.fromtimestamp(int(values['timestamp']), UTC)
        except (ValueError, OverflowError, OSError):
            raise CleanError('Invalid website scrobble timestamp; aborting.') from None
        track_link = row.locator('td.chartlist-name').get_by_role('link', exact=True, name=values['track_name'])
        if track_link.count() != 1:
            raise CleanError('Visible track name disagrees with deletion form; aborting.')
        artist_links = self.page.get_by_role('link', name=values['artist_name'], exact=True)
        if not any(link.is_visible() for link in artist_links.all()):
            raise CleanError('Artist cannot be verified on the visible page; aborting.')
        # Cross-check exact form seconds against the site's visible minute and timezone.
        zone_match = re.search(r'Time zone:\s*([A-Za-z0-9_+\-/]+)', self.page.locator('body').inner_text())
        date = row.locator('td.chartlist-timestamp [title]')
        if not zone_match or date.count() != 1:
            raise CleanError('Visible date or website timezone is unavailable; aborting.')
        try:
            visible = datetime.strptime(date.get_attribute('title'), '%A %d %b %Y, %I:%M%p')
            local = timestamp.astimezone(ZoneInfo(zone_match.group(1))).replace(tzinfo=None, second=0)
        except (TypeError, ValueError, ZoneInfoNotFoundError):
            raise CleanError('Website date format is not recognized; use the English website.') from None
        if visible != local:
            raise CleanError('Visible date disagrees with exact scrobble timestamp; aborting.')
        return WebsiteEntry(values['artist_name'], values['track_name'], timestamp, self.page.url, index)

    def snapshot(self, target: Scrobble) -> list[WebsiteEntry]:
        url = self.track_url(target)
        fallback = target.key in self.library_fallback_tracks
        if fallback:
            url = (f'https://www.last.fm/user/{quote(self.username, safe="")}/library?'
                   + urlsplit(url).query)
        base = urlsplit(url)
        entries = []
        visited = set()
        while True:
            if url in visited or len(visited) >= 100:
                raise CleanError('Unexpected website pagination; aborting.')
            visited.add(url)
            try:
                self.navigate(url)
            except TrackPageRedirect:
                if fallback:
                    raise
                self.library_fallback_tracks.add(target.key)
                print(f'Last.fm redirected {target.artist} — {target.track}; '
                      'checking exact entries in the main library. This may take a few minutes.', flush=True)
                return self.snapshot(target)
            rows = self.page.locator('tr[data-scrobble-row]')
            if rows.count() == 0:
                raise CleanError('Expected scrobble rows are missing; aborting.')
            visible_keys = None
            if fallback:
                print(f'Checking main-library page {len(visited)} for {target.artist} — {target.track}...', flush=True)
                visible_keys = rows.evaluate_all('''els => els.map(e => ({
                    artist: e.querySelector('td.chartlist-artist a')?.textContent,
                    track: e.querySelector('td.chartlist-name a')?.textContent
                }))''')
            for index, row in enumerate(rows.all()):
                if visible_keys is not None:
                    visible = visible_keys[index]
                    if not visible.get('artist') or not visible.get('track'):
                        raise CleanError('Main-library row identity is unavailable; aborting.')
                    if (normalize(visible['artist']), normalize(visible['track'])) != target.key:
                        continue
                entry = self.read_entry(row, index)
                if (normalize(entry.artist), normalize(entry.track)) != target.key:
                    if fallback:
                        continue
                    raise CleanError('Track history contains an unexpected artist/title; aborting.')
                if self.start <= entry.timestamp <= self.end:
                    entries.append(entry)
            next_link = self.page.get_by_role('link', name='Next', exact=True)
            if next_link.count() == 0:
                break
            if next_link.count() != 1:
                raise CleanError('Pagination is ambiguous; aborting.')
            url = urljoin(self.page.url, next_link.get_attribute('href') or '')
            following = urlsplit(url)
            query = parse_qs(following.query)
            base_query = parse_qs(base.query)
            if (following.scheme != base.scheme or following.netloc != base.netloc
                    or following.path != base.path or set(query) != {'from','to','page'}
                    or query.get('from') != base_query['from'] or query.get('to') != base_query['to']
                    or query.get('page') != [str(len(visited)+1)]):
                raise CleanError('Pagination leaves the expected history range; aborting.')
        return entries

    def revisit_library_locations(self, target: Scrobble, expected: list[Scrobble]) -> list[WebsiteEntry] | None:
        """Reuse page locations, never cached row contents or positions."""
        wanted = Counter(row.identity for row in expected)
        saved = [entry for entry in self.library_locations.get(target.key, [])
                 if entry.identity in wanted]
        if Counter(entry.identity for entry in saved) != wanted:
            return None
        # Visit the target's page last so the menu can be opened without another reload.
        urls = list(dict.fromkeys(entry.page_url for entry in saved))
        target_url = next((entry.page_url for entry in saved if entry.identity == target.identity), None)
        if target_url is None:
            return None
        urls.remove(target_url)
        urls.append(target_url)
        print(f'Rechecking {len(urls)} remembered library page(s) for {target.artist} — {target.track}...', flush=True)
        fresh = []
        for url in urls:
            self.navigate(url)
            for index, row in enumerate(self.page.locator('tr[data-scrobble-row]').all()):
                entry = self.read_entry(row, index)
                if (normalize(entry.artist), normalize(entry.track)) == target.key and self.start <= entry.timestamp <= self.end:
                    fresh.append(entry)
        if Counter(entry.identity for entry in fresh) != wanted:
            print('Remembered entries moved or changed; repeating the full library search.', flush=True)
            return None
        return fresh

    def prepare(self, target: Scrobble, original: Scrobble, expected: list[Scrobble], *, use_cached: bool = False):
        snapshot = None
        if use_cached and target.key in self.library_fallback_tracks:
            snapshot = self.revisit_library_locations(target, expected)
        if snapshot is None:
            snapshot = self.snapshot(target)
        require_snapshot(snapshot, expected)
        matches = [entry for entry in snapshot if entry.identity == target.identity]
        if len(matches) != 1 or sum(e.identity == original.identity for e in snapshot) != 1:
            raise CleanError('Target or retained original is not uniquely present; aborting.')
        if target.key in self.library_fallback_tracks:
            self.library_locations[target.key] = snapshot
        entry = matches[0]
        # Snapshot usually leaves us on the target page; avoid loading it twice.
        # For a paginated history, navigate back only when the target is on another page.
        if self.page.url != entry.page_url:
            self.navigate(entry.page_url)
        rows = self.page.locator('tr[data-scrobble-row]')
        # Do not trust a saved row index after a navigation or history change.
        matched = []
        for index, row in enumerate(rows.all()):
            if self.read_entry(row, index).identity == target.identity:
                matched.append(row)
        if len(matched) != 1:
            raise CleanError('Target changed during browser verification; aborting.')
        row = matched[0]
        # Hover-only controls may be absent from the accessibility tree until revealed.
        # Count the actual controls, including hidden ones, so a second button is never ignored.
        more = row.get_by_role('button', name='More', exact=True, include_hidden=True)
        if more.count() != 1:
            raise CleanError(f'Scrobble menu layout is ambiguous ({more.count()} More buttons); aborting.')
        row.hover()
        more.wait_for(state='visible', timeout=10000)
        # Keyboard navigation avoids overlapping table cells; never force a hidden click.
        more.focus()
        if more.get_attribute('aria-expanded') != 'true':
            more.press('Enter')
        delete = row.get_by_role('button', name='Delete scrobble', exact=True)
        delete.wait_for(state='visible', timeout=10000)
        if self.read_entry(row, entry.row_index).identity != target.identity:
            raise CleanError('Opened menu does not match the target; aborting.')
        return row, delete

    def delete_prepared(self, prepared, target: Scrobble) -> None:
        row, button = prepared
        self.check_account()
        if self.read_entry(row, 0).identity != target.identity:
            raise CleanError('Target identity changed immediately before deletion; aborting.')
        element = row.element_handle()
        button.focus()
        button.press('Enter')  # The one and only destructive browser action.
        self.page.wait_for_function(
            "el => !el.isConnected || el.dataset.ajaxFormState === 'deleted'",
            arg=element, timeout=15000)
        if self.unexpected_dialog:
            raise CleanError('Unexpected confirmation dialog; deletion outcome unverified.')


@contextmanager
def browser_deletion(profile: Path, username: str, start: datetime, end: datetime):
    from playwright.sync_api import sync_playwright, Error
    if not profile.exists():
        raise CleanError('Browser profile is missing. Run --login first.')
    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                str(profile), headless=False, viewport={'width':1440, 'height':1000})
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.set_default_timeout(10000)
                yield BrowserDeletion(page, username, start, end)
            finally:
                context.close()
    except Error:
        raise CleanError('Browser operation failed. Batch stopped; check the audit for any unverified attempt. '
                         'Close other profile windows and retry --check-browser before further deletion.') from None


def verify_deletion(browser, target: Scrobble, original: Scrobble,
                    remaining: list[Scrobble], username: str, key: str,
                    attempt: dict, checkpoint) -> None:
    """Poll reads only. Permit the exact pre-delete state while Last.fm catches up."""
    web_before = Counter(row.identity for row in remaining if row.key == target.key)
    api_before = Counter(row.identity for row in remaining
                         if original.timestamp <= row.timestamp <= target.timestamp)
    web_after, api_after = web_before.copy(), api_before.copy()
    web_after.subtract([target.identity])
    api_after.subtract([target.identity])
    web_after, api_after = +web_after, +api_after
    observations = attempt.setdefault('verification_checks', [])
    delays = (0, 1, 2, 4, 8, 15, 15)
    for number, delay in enumerate(delays, 1):
        if delay:
            print(f'Waiting for Last.fm history to update (check {number}/{len(delays)}); '
                  'the delete action will not be repeated.', flush=True)
            time.sleep(delay)
        observation = {'checked_at':datetime.now(UTC)}
        observations.append(observation)
        actual_web = Counter(row.identity for row in browser.snapshot(target))
        observation['website'] = ('verified' if actual_web == web_after else
                                  'unchanged' if actual_web == web_before else 'unexpected')
        checkpoint()
        if observation['website'] == 'unexpected':
            raise CleanError('Unexpected website history change after deletion; batch stopped. '
                             'The original or another scrobble may have changed; inspect manually.')
        fresh = fetch_scrobbles(username, key, original.timestamp, target.timestamp)
        actual_api = Counter(row.identity for row in fresh)
        observation['api'] = ('verified' if actual_api == api_after else
                              'unchanged' if actual_api == api_before else 'unexpected')
        checkpoint()
        if observation['api'] == 'unexpected':
            raise CleanError('Unexpected API history change after deletion; batch stopped. Inspect manually.')
        if observation['website'] == observation['api'] == 'verified':
            return
    raise CleanError('Deletion verification timed out while Last.fm still returned the pre-deletion '
                     'history. Batch stopped without repeating the delete action; check manually before retrying.')


def process_queue(queue: list[Candidate], rows: list[Scrobble], start: datetime, end: datetime,
                  username: str, key: str, profile: Path, audit: dict, audit_path: Path,
                  check_only: bool = False) -> None:
    by_id = {row.id:row for row in rows}
    remaining = list(rows)
    audit.setdefault('attempted_deletions', [])
    audit.setdefault('browser_checks', [])
    def track_history(target):
        return [row for row in remaining if row.key == target.key]
    try:
        with browser_deletion(profile, username, start, end) as browser:
            # Read-only preflight of the entire queue before the first mutation.
            for candidate in queue:
                target, original = by_id[candidate.delete_id], by_id[candidate.keep_id]
                browser.prepare(target, original, track_history(target))
                audit['browser_checks'].append({'candidate':asdict(candidate), 'verified':True})
                save_json(audit_path, audit)
                print(f'VERIFIED ID {target.id}: {target.artist} — {target.track} / {display_time(target.timestamp)}', flush=True)
            if check_only:
                for candidate in queue:
                    audit['skipped_deletions'].append({'candidate':asdict(candidate),'reason':'Read-only browser check'})
                return
            for candidate in queue:
                target, original = by_id[candidate.delete_id], by_id[candidate.keep_id]
                prepared = browser.prepare(target, original, track_history(target), use_cached=True)
                attempt = {'candidate':asdict(candidate), 'scrobble':asdict(target), 'state':'unverified'}
                audit['attempted_deletions'].append(attempt)
                save_json(audit_path, audit)  # Persist intent BEFORE touching a destructive control.
                browser.delete_prepared(prepared, target)
                verify_deletion(browser, target, original, remaining, username, key, attempt,
                                lambda: save_json(audit_path, audit))
                attempt['state'] = 'verified_deleted'
                audit['confirmed_deletions'].append({'candidate':asdict(candidate), 'scrobble':asdict(target)})
                remaining = [row for row in remaining if row.id != target.id]
                save_json(audit_path, audit)
                print(f'DELETED: {target.artist} — {target.track} / {display_time(target.timestamp)} (ID {target.id})', flush=True)
    except BaseException:
        attempted = {a['candidate']['delete_id'] for a in audit['attempted_deletions']}
        for candidate in queue:
            if candidate.delete_id not in attempted:
                audit['skipped_deletions'].append({'candidate':asdict(candidate),'reason':'Batch aborted before deletion attempt'})
        # Attempted-but-unverified items are deliberately NOT reported as safely skipped.
        raise


def login(profile: Path, username: str) -> None:
    """Save a visible, manually authenticated session without deleting anything."""
    from playwright.sync_api import sync_playwright, Error
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(str(profile), headless=False)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto('https://www.last.fm/login', wait_until='domcontentloaded')
                input('Log in manually in the browser, then press Enter here. ')
                page.goto(f'https://www.last.fm/user/{quote(username, safe="")}/library',
                          wait_until='domcontentloaded')
                input('Browser session is saved. Press Enter to close the browser. ')
            finally:
                context.close()
    except Error:
        raise CleanError('Browser login failed. Install Chromium with: python -m playwright install chromium') from None


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog='lastfm-clean', description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--dry-run', action='store_true', help='fetch and analyze only; never delete')
    modes.add_argument('--delete-safe', action='store_true', help='confirm once, then delete verified high-confidence duplicates')
    modes.add_argument('--review', action='store_true', help='select review candidates interactively for verified deletion')
    modes.add_argument('--check-browser', action='store_true', help='verify safe targets in browser without deleting')
    modes.add_argument('--login', action='store_true', help='save a manual visible Playwright login only')
    parser.add_argument('--max-delete', type=int, default=100)
    parser.add_argument('--env-file', type=Path, default=Path(__file__).resolve().with_name('.env'))
    parser.add_argument('--data-dir', type=Path, default=Path.home()/'.lastfm-clean')
    args = parser.parse_args(argv)
    if not any((args.dry_run, args.delete_safe, args.review, args.check_browser, args.login)):
        from dotenv import dotenv_values
        default = os.getenv('LASTFM_DEFAULT_MODE')
        if default is None:
            default = dotenv_values(args.env_file).get('LASTFM_DEFAULT_MODE', 'delete-safe')
        args.delete_safe = default == 'delete-safe'
        args.dry_run = not args.delete_safe
    if args.max_delete < 1:
        parser.error('--max-delete must be positive')
    return args


def select_review_candidates(candidates: list[Candidate], rows: list[Scrobble], audit: dict) -> list[Candidate]:
    print('\nChoose review candidates for deletion. Selected entries will be verified before deletion.')
    queue = []
    quitting = False
    for number, candidate in enumerate(candidates, 1):
        if candidate.confidence != 'REVIEW':
            continue
        answer = 'quit' if quitting else ''
        if not quitting:
            show_candidate(candidate, rows, number)
            while answer not in ('y', 'n', 's', 'skip', 'q', 'quit'):
                answer = input('Delete this duplicate after browser verification? [y/n/skip/quit] ').strip().lower() or 'skip'
        if answer == 'y':
            queue.append(candidate)
        else:
            quitting = answer in ('q', 'quit')
            audit['skipped_deletions'].append({'candidate':asdict(candidate), 'reason':answer})
    return queue


def main(argv=None) -> int:
    if sys.version_info < (3,12):
        print('Python 3.12 or newer is required.', file=sys.stderr)
        return 2
    args = parse_args(argv)
    end = datetime.now(UTC).replace(microsecond=0)
    start = end-timedelta(days=7)
    run_id = end.strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:8]
    logs = args.data_dir.expanduser()/'logs'
    audit = {'run_timestamp':end, 'window':{'start':start,'end':end},
             'mode':'check-browser' if args.check_browser else 'login' if args.login else 'delete-safe' if args.delete_safe else 'review' if args.review else 'dry-run',
             'scrobbles_fetched':0, 'candidates':[], 'album_runs':[],
             'proposed_deletions':[], 'attempted_deletions':[], 'confirmed_deletions':[], 'skipped_deletions':[], 'errors':[]}
    audit_path = logs/(run_id+'-audit.json')
    status = 0
    try:
        logs.mkdir(parents=True, exist_ok=True, mode=0o700)
        from dotenv import dotenv_values
        config = dotenv_values(args.env_file)
        username = (os.getenv('LASTFM_USERNAME', config.get('LASTFM_USERNAME')) or '').strip()
        key = (os.getenv('LASTFM_API_KEY', config.get('LASTFM_API_KEY')) or '').strip()
        if not username or (not key and not args.login):
            raise CleanError('Set LASTFM_USERNAME and LASTFM_API_KEY in environment or .env.')
        if args.login:
            login(args.data_dir.expanduser()/'browser-profile', username)
        else:
            rows = fetch_scrobbles(username,key,start,end)
            audit['scrobbles_fetched'] = len(rows)
            backup = logs/(run_id+'-history.json')
            save_json(backup, {'username':username,'window':audit['window'],
                               'scrobbles':[asdict(r) for r in rows]})
            audit['backup'] = str(backup)
            candidates,runs = detect_duplicates(rows)
            audit['candidates'] = [asdict(c) for c in candidates]
            audit['album_runs'] = [asdict(r) for r in runs]
            print(f'LAST.FM DUPLICATE SCAN\nWindow: {display_time(start)} -> {display_time(end)}')
            print(f'Scrobbles scanned: {len(rows)}\nBackup: {backup}')
            for confidence in ('HIGH','REVIEW'):
                print(f'\n{"HIGH CONFIDENCE" if confidence == "HIGH" else confidence}: '
                      f'{sum(c.confidence == confidence for c in candidates)}')
                for number,candidate in enumerate(candidates,1):
                    if candidate.confidence == confidence:
                        show_candidate(candidate,rows,number)
            for run in runs:
                print(f'\nALBUM RUN ({run.confidence}): {run.artist} — {run.album or "unknown album"}; '
                      f'{run.matching_tracks} tracks; offsets {run.offsets_seconds}s; '
                      f'proposed IDs {run.delete_ids}')
            def execute_queue(queue: list[Candidate], safe_only: bool, check_only: bool = False) -> None:
                deleted_ids = {item['candidate']['delete_id'] for item in audit['confirmed_deletions']}
                current_rows = [row for row in rows if row.id not in deleted_ids]
                available = args.max_delete - len(deleted_ids)
                audit['proposed_deletions'].extend(asdict(c) for c in queue)
                print(f'\nSelected deletion proposals: {len(queue)} (remaining run limit {available})')
                try:
                    queue = validate_queue(queue, current_rows, start, end, available, safe_only)
                except CleanError as error:
                    for candidate in queue:
                        audit['skipped_deletions'].append({'candidate':asdict(candidate), 'reason':str(error)})
                    raise
                save_json(audit_path, audit)
                confirmed = True
                if queue and safe_only and not check_only:
                    confirmed = input(f'Delete all {len(queue)} high-confidence duplicate scrobbles? [y/N] ').strip().lower() == 'y'
                if not confirmed:
                    for candidate in queue:
                        audit['skipped_deletions'].append({'candidate':asdict(candidate), 'reason':'User declined confirmation'})
                elif queue:
                    process_queue(queue, current_rows, start, end, username, key,
                                  args.data_dir.expanduser()/'browser-profile', audit, audit_path,
                                  check_only=check_only)

            safe = [c for c in candidates if c.confidence == 'HIGH']
            review = [c for c in candidates if c.confidence == 'REVIEW']
            if args.delete_safe:
                execute_queue(safe, safe_only=True)
                if review:
                    answer = input(f'Review {len(review)} ambiguous duplicate candidates now? [y/N] ').strip().lower()
                    if answer == 'y':
                        execute_queue(select_review_candidates(candidates, rows, audit), safe_only=False)
                    else:
                        for candidate in review:
                            audit['skipped_deletions'].append({'candidate':asdict(candidate), 'reason':'User declined manual review'})
            elif args.review:
                for candidate in safe:
                    audit['skipped_deletions'].append({'candidate':asdict(candidate), 'reason':'Not a REVIEW candidate'})
                execute_queue(select_review_candidates(candidates, rows, audit), safe_only=False)
            elif args.check_browser:
                for candidate in review:
                    audit['skipped_deletions'].append({'candidate':asdict(candidate), 'reason':'REVIEW excluded from browser safe-target check'})
                execute_queue(safe, safe_only=True, check_only=True)
            else:
                audit['proposed_deletions'] = [asdict(c) for c in candidates]
                for candidate in candidates:
                    audit['skipped_deletions'].append({'candidate':asdict(candidate), 'reason':'Dry-run: no deletion requested'})
                print('\nDry-run complete. No scrobbles deleted.')
            if not args.dry_run:
                print(f"\nCompleted. Verified deletions: {len(audit['confirmed_deletions'])}.")
    except (CleanError, EOFError, KeyboardInterrupt, OSError, ImportError) as error:
        if isinstance(error,CleanError):
            message = str(error)
        elif isinstance(error,ImportError):
            message = 'Missing dependency. Run: python -m pip install -r requirements.txt'
        elif isinstance(error,(EOFError,KeyboardInterrupt)):
            message = 'Cancelled. See audit for completed or unverified deletion attempts.'
        else:
            message = 'Local filesystem operation failed. Batch stopped; check prior audit before retrying.'
        audit['errors'].append(message)
        print(message,file=sys.stderr)
        status = 2
    finally:
        for attempt in audit['attempted_deletions']:
            if attempt['state'] == 'unverified':
                print(f'UNVERIFIED DELETION ATTEMPT ID {attempt["candidate"]["delete_id"]}: check Last.fm manually before retrying.', file=sys.stderr)
        for skipped in audit['skipped_deletions']:
            print(f'SKIPPED ID {skipped["candidate"]["delete_id"]}: {skipped["reason"]}')
        try:
            save_json(logs/(run_id+'-audit.json'),audit)
            print(f'Audit: {logs/(run_id+"-audit.json")}')
        except OSError:
            print('Could not save final audit log. Check prior audit and Last.fm before retrying.',file=sys.stderr)
            status = 2
    return status


if __name__ == '__main__':
    raise SystemExit(main())
