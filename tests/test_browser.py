"""Optional isolated Chromium tests. Every request is intercepted; no live account is used."""
from datetime import datetime, timedelta, timezone
import os
import unittest
from urllib.parse import urlsplit, parse_qs, urlencode
from unittest.mock import patch
from zoneinfo import ZoneInfo

from lastfm_clean import BrowserDeletion, Scrobble, CleanError, require_snapshot


@unittest.skipUnless(os.getenv('LASTFM_RUN_BROWSER_TESTS') == '1', 'Set LASTFM_RUN_BROWSER_TESTS=1 for isolated Chromium tests')
class OfflineBrowserTests(unittest.TestCase):
    def setUp(self):
        from playwright.sync_api import sync_playwright
        self.runtime = sync_playwright().start()
        self.browser = self.runtime.chromium.launch(headless=True)
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.page.set_default_timeout(1500)
        self.deleted = []
        self.wrong_date = False
        self.account = 'example'
        self.wrong_form = False
        self.throttle_responses = 0
        self.throttle_status = 200
        self.page_requests = 0
        self.malformed_layout = False
        self.redirect_suffix = None
        self.redirect_other_account = False
        self.grouped_library = False
        self.library_page_size = None
        self.hover_only_menu = False
        self.duplicate_menu = False
        base = datetime(2024,1,15,20,30,0,tzinfo=timezone.utc)
        self.rows = [Scrobble(i,'ExampleBand','Example Song','Album',base+timedelta(seconds=14*i)) for i in range(2)]
        self.page.expose_function('fixtureDelete',lambda stamp:self.deleted.append(int(stamp)))
        self.context.route('**/*',self.respond)
        self.adapter = BrowserDeletion(self.page,'example',base-timedelta(days=1),base+timedelta(days=1))
        self.adapter.navigation_interval = 0
        self.adapter.rate_limit_delays = (0, 0)

    def tearDown(self):
        self.context.close()
        self.browser.close()
        self.runtime.stop()

    def respond(self,route):
        if not route.request.url.startswith('https://www.last.fm/user/'):
            route.abort()
            return
        self.page_requests += 1
        if self.redirect_suffix and '/_/Example+Song?' in route.request.url:
            url = route.request.url.replace('/_/Example+Song?', '/_/'+self.redirect_suffix+'?')
            if self.redirect_other_account:
                url = url.replace('/user/example/', '/user/someone-else/')
            route.fulfill(status=302, headers={'Location':url})
            return
        if self.throttle_responses:
            self.throttle_responses -= 1
            route.fulfill(status=self.throttle_status, content_type='text/html; charset=utf-8', body='<h1>You’re requesting too many pages</h1>')
            return
        body = f'<a aria-controls="auth-dropdown" href="/user/{self.account}">Account</a><a href="/music/ExampleBand">ExampleBand</a>'
        body += '<p>Time zone: America/Los_Angeles</p><table><thead><tr><th>Timestamp</th></tr></thead><tbody>'
        displayed = [r for r in self.rows if int(r.timestamp.timestamp()) not in self.deleted]
        next_query = None
        if self.library_page_size and '/library?' in route.request.url:
            query = parse_qs(urlsplit(route.request.url).query)
            page_number = int(query.get('page', ['1'])[0])
            start = (page_number-1)*self.library_page_size
            if len(displayed) > start+self.library_page_size:
                query['page'] = [str(page_number+1)]
                next_query = urlencode(query, doseq=True)
            displayed = displayed[start:start+self.library_page_size]
        for row in displayed:
            stamp = int(row.timestamp.timestamp())
            if stamp in self.deleted: continue
            date = row.timestamp.astimezone(ZoneInfo('America/Los_Angeles'))
            title = date.strftime('%A %d %b %Y, %I:%M%p')
            if self.wrong_date: title='Monday 15 Jan 2024, 12:29pm'
            form_stamp = stamp+100 if self.wrong_form else stamp
            if self.grouped_library and row.id == 1 and '/library?' in route.request.url:
                body += '</tbody></table><table><thead><tr><th>Timestamp</th></tr></thead><tbody>'
            body += f'''<tr data-scrobble-row data-ajax-form-state="">
                <td class="chartlist-name"><a href="/music/ExampleBand/_/Example+Song">{row.track}</a></td>
                <td class="chartlist-artist"><a href="/music/ExampleBand">ExampleBand</a></td>
                <td><button type="button" aria-expanded="false" onclick="this.setAttribute('aria-expanded','true');this.nextElementSibling.hidden=false">More</button>
                <form method="POST" hidden>
                <input type="hidden" name="artist_name" value="ExampleBand">
                <input type="hidden" name="track_name" value="{row.track}">
                <input type="hidden" name="timestamp" value="{form_stamp}">
                <button type="submit" data-ajax-form-sets-state="deleted">Delete scrobble</button></form></td>
                <td class="chartlist-timestamp"><span title="{title}">{date.strftime('%d %b %I:%M%p')}</span></td></tr>'''
        body += '''</tbody></table><script>
            document.querySelectorAll('form').forEach(form=>form.addEventListener('submit',async event=>{
                event.preventDefault();
                await window.fixtureDelete(form.elements.timestamp.value);
                form.closest('tr').dataset.ajaxFormState='deleted';
            }));
            </script>'''
        if self.hover_only_menu:
            body += '<style>tr[data-scrobble-row] button[aria-expanded] {visibility:hidden} tr[data-scrobble-row]:hover button[aria-expanded] {visibility:visible}</style>'
        if self.duplicate_menu:
            body = body.replace('>More</button>', '>More</button><button hidden>More</button>')
        if next_query:
            body += f'<a href="?{next_query}">Next</a>'
        if self.malformed_layout:
            body = body.replace('<th>Timestamp</th>', '<th>Unknown</th>')
        route.fulfill(status=200,content_type='text/html',body=body)

    def test_same_minute_pair_targets_second_and_verifies_original_remains(self):
        prepared=self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertEqual(self.deleted,[])
        self.adapter.delete_prepared(prepared,self.rows[1])
        require_snapshot(self.adapter.snapshot(self.rows[1]),[self.rows[0]])
        self.assertEqual(self.deleted,[int(self.rows[1].timestamp.timestamp())])

    def test_mismatched_visible_date_stops_before_click(self):
        self.wrong_date=True
        with self.assertRaises(CleanError): self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertEqual(self.deleted,[])

    def test_wrong_account_stops_before_click(self):
        self.account='someone-else'
        with self.assertRaises(CleanError): self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertEqual(self.deleted,[])

    def test_wrong_form_timestamp_stops_before_click(self):
        self.wrong_form=True
        with self.assertRaises(CleanError): self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertEqual(self.deleted,[])

    def test_http_200_throttle_page_is_retried_without_delete(self):
        self.throttle_responses=1
        self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertEqual(self.page_requests,2)
        self.assertEqual(self.deleted,[])

    def test_http_429_is_retried_without_delete(self):
        self.throttle_responses=1
        self.throttle_status=429
        self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertEqual(self.page_requests,2)
        self.assertEqual(self.deleted,[])

    def test_persistent_throttling_stops_with_specific_error(self):
        self.throttle_responses=10
        with self.assertRaisesRegex(CleanError,'rate-limiting'):
            self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertEqual(self.page_requests,3)
        self.assertEqual(self.deleted,[])

    def test_single_page_prepare_does_not_reload_target(self):
        self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertEqual(self.page_requests,1)
        self.assertEqual(self.deleted,[])

    def test_actual_layout_change_still_aborts_without_retry(self):
        self.malformed_layout=True
        with self.assertRaisesRegex(CleanError,'layout'):
            self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertEqual(self.page_requests,1)
        self.assertEqual(self.deleted,[])

    def test_page_visits_are_paced(self):
        from unittest.mock import patch
        self.adapter.navigation_interval=6
        with patch('lastfm_clean.time.monotonic',side_effect=[100,101,106]), patch('lastfm_clean.time.sleep') as sleep:
            self.adapter.pace_navigation()
            self.adapter.pace_navigation()
        sleep.assert_called_once_with(5)

    def test_track_spelling_redirect_uses_exact_library_entries(self):
        self.redirect_suffix='Example+Song.'
        self.grouped_library=True
        original_rows=list(self.rows)
        self.rows.append(Scrobble(2,'ExampleBand','Example Song.','Album',self.rows[0].timestamp+timedelta(seconds=1)))
        self.adapter.prepare(original_rows[1],original_rows[0],original_rows)
        self.assertIn(original_rows[1].key,self.adapter.library_fallback_tracks)
        self.assertIn('/library?',self.page.url)
        self.assertEqual(self.deleted,[])

    def test_redirect_to_other_account_still_aborts(self):
        self.redirect_suffix='Other'
        self.redirect_other_account=True
        with self.assertRaisesRegex(CleanError,'redirect'):
            self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertEqual(self.adapter.library_fallback_tracks,set())
        self.assertEqual(self.deleted,[])

    def test_fallback_missing_exact_title_still_aborts(self):
        self.redirect_suffix='Other'
        target,original=self.rows[1],self.rows[0]
        self.rows=[Scrobble(r.id,r.artist,'Example Song.','Album',r.timestamp) for r in self.rows]
        with self.assertRaisesRegex(CleanError,'history differs'):
            self.adapter.prepare(target,original,[original,target])
        self.assertEqual(self.deleted,[])

    def setup_cached_library(self):
        self.redirect_suffix='Other'
        self.library_page_size=2
        pair=list(self.rows)
        self.rows.extend(Scrobble(i,'ExampleBand',f'Other {i}','Album',pair[0].timestamp+timedelta(seconds=i)) for i in (2,3))
        self.adapter.prepare(pair[1],pair[0],pair)
        return pair

    def test_cached_lookup_reloads_one_page_and_post_delete_still_scans_all(self):
        pair=self.setup_cached_library()
        before=self.page_requests
        with patch.object(self.adapter,'snapshot',wraps=self.adapter.snapshot) as full_search:
            prepared=self.adapter.prepare(pair[1],pair[0],pair,use_cached=True)
            full_search.assert_not_called()
        self.assertEqual(self.page_requests-before,1)
        self.assertEqual(self.deleted,[])
        self.adapter.delete_prepared(prepared,pair[1])
        before=self.page_requests
        require_snapshot(self.adapter.snapshot(pair[1]),[pair[0]])
        self.assertEqual(self.page_requests-before,2)
        self.assertEqual(self.deleted,[int(pair[1].timestamp.timestamp())])

    def test_moved_target_falls_back_to_full_search(self):
        pair=self.setup_cached_library()
        self.rows=[self.rows[0],self.rows[2],self.rows[1],self.rows[3]]
        with patch.object(self.adapter,'snapshot',wraps=self.adapter.snapshot) as full_search:
            self.adapter.prepare(pair[1],pair[0],pair,use_cached=True)
            full_search.assert_called_once_with(pair[1])
        self.assertIn('page=2',self.page.url)
        self.assertEqual(self.deleted,[])

    def test_missing_original_in_cached_page_aborts_after_full_search(self):
        pair=self.setup_cached_library()
        self.rows=self.rows[1:]
        with patch.object(self.adapter,'snapshot',wraps=self.adapter.snapshot) as full_search:
            with self.assertRaisesRegex(CleanError,'history differs'):
                self.adapter.prepare(pair[1],pair[0],pair,use_cached=True)
            full_search.assert_called_once_with(pair[1])
        self.assertEqual(self.deleted,[])

    def test_cached_recheck_validates_original_on_separate_page(self):
        pair=self.setup_cached_library()
        self.rows=[self.rows[0],self.rows[2],self.rows[1],self.rows[3]]
        self.adapter.prepare(pair[1],pair[0],pair)
        before=self.page_requests
        with patch.object(self.adapter,'snapshot',wraps=self.adapter.snapshot) as full_search:
            self.adapter.prepare(pair[1],pair[0],pair,use_cached=True)
            full_search.assert_not_called()
        self.assertEqual(self.page_requests-before,2)
        self.assertEqual(self.deleted,[])

    def test_hover_only_menu_is_revealed_before_keyboard_activation(self):
        self.hover_only_menu=True
        self.adapter.navigate(self.adapter.track_url(self.rows[1]))
        row=self.page.locator('tr[data-scrobble-row]').nth(1)
        self.assertEqual(row.get_by_role('button',name='More',exact=True).count(),0)
        self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertTrue(self.page.get_by_role('button',name='Delete scrobble',exact=True).is_visible())
        self.assertEqual(self.deleted,[])

    def test_hidden_duplicate_more_button_remains_ambiguous(self):
        self.duplicate_menu=True
        with self.assertRaisesRegex(CleanError,'2 More buttons'):
            self.adapter.prepare(self.rows[1],self.rows[0],self.rows)
        self.assertEqual(self.deleted,[])


if __name__=='__main__': unittest.main()
