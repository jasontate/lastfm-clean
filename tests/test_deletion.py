from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from lastfm_clean import (Scrobble, CleanError, WebsiteEntry, detect_duplicates,
                          require_snapshot, process_queue, main, parse_args, verify_deletion)

BASE = datetime.now(timezone.utc).replace(microsecond=0)-timedelta(hours=2)
ROWS = [Scrobble(i,'Artist','Track','Album',BASE+timedelta(seconds=i*20)) for i in range(3)]


def entry(row):
    return WebsiteEntry(row.artist,row.track,row.timestamp,'https://www.last.fm/',row.id)


class FakeBrowser:
    def __init__(self, fail_preflight=False, fail_after_click=False):
        self.rows=list(ROWS)
        self.clicks=[]
        self.prepared=[]
        self.fail_preflight=fail_preflight
        self.fail_after_click=fail_after_click
    def prepare(self,target,original,expected,*,use_cached=False):
        self.prepared.append(target.id)
        if self.fail_preflight and target.id==2: raise CleanError('layout changed')
        require_snapshot(self.snapshot(target),expected)
        return target
    def snapshot(self,target): return [entry(r) for r in self.rows]
    def delete_prepared(self,prepared,target):
        self.clicks.append(target.id)
        self.rows=[r for r in self.rows if r.id!=target.id]
        if self.fail_after_click: raise CleanError('Verification failed')


class DeletionTests(unittest.TestCase):
    def run_queue(self,browser,check_only=False):
        queue,_=detect_duplicates(ROWS)
        @contextmanager
        def factory(*args): yield browser
        self.audit={'confirmed_deletions':[],'skipped_deletions':[]}
        with tempfile.TemporaryDirectory() as tmp, patch('lastfm_clean.browser_deletion',factory), \
                patch('lastfm_clean.fetch_scrobbles',side_effect=lambda u,k,a,b:[r for r in browser.rows if a<=r.timestamp<=b]):
            process_queue(queue,ROWS,BASE,BASE+timedelta(days=1),'u','secret',Path(tmp),
                          self.audit,Path(tmp)/'audit.json',check_only)

    def test_verified_deletion_retains_first_across_streak(self):
        browser=FakeBrowser()
        self.run_queue(browser)
        self.assertEqual(browser.clicks,[1,2])
        self.assertEqual([r.id for r in browser.rows],[0])
        self.assertEqual(len(self.audit['confirmed_deletions']),2)
        self.assertTrue(all(a['state']=='verified_deleted' for a in self.audit['attempted_deletions']))

    def test_read_only_check_never_calls_delete(self):
        browser=FakeBrowser()
        self.run_queue(browser,True)
        self.assertEqual(browser.clicks,[])
        self.assertEqual(len(self.audit['browser_checks']),2)
        self.assertEqual(len(self.audit['skipped_deletions']),2)

    def test_entire_queue_preflight_precedes_deletion(self):
        browser=FakeBrowser(fail_preflight=True)
        with self.assertRaises(CleanError): self.run_queue(browser)
        self.assertEqual(browser.clicks,[])
        self.assertEqual(len(self.audit['skipped_deletions']),2)

    def test_uncertain_action_is_not_retried_or_reported_as_skipped(self):
        browser=FakeBrowser(fail_after_click=True)
        with self.assertRaises(CleanError): self.run_queue(browser)
        self.assertEqual(browser.clicks,[1])
        self.assertEqual(self.audit['confirmed_deletions'],[])
        self.assertEqual(self.audit['attempted_deletions'][0]['state'],'unverified')
        self.assertEqual([s['candidate']['delete_id'] for s in self.audit['skipped_deletions']],[2])

    def test_missing_original_and_unexpected_extra_rows_rejected(self):
        for entries in ([entry(ROWS[1])],[entry(r) for r in ROWS]+[entry(ROWS[0])]):
            with self.assertRaises(CleanError): require_snapshot(entries,ROWS)

    def test_wrong_timestamp_rejected_even_when_visible_names_match(self):
        with self.assertRaises(CleanError):
            require_snapshot([entry(ROWS[0]),entry(ROWS[0]),entry(ROWS[2])],ROWS)

    def test_default_requires_confirmation_and_declining_never_opens_browser(self):
        with tempfile.TemporaryDirectory() as tmp, patch('lastfm_clean.fetch_scrobbles',return_value=ROWS), \
                patch('builtins.input',return_value='n') as prompt, \
                patch('lastfm_clean.browser_deletion') as browser, \
                patch.dict('os.environ',{'LASTFM_USERNAME':'example','LASTFM_API_KEY':'SECRET'},clear=True):
            self.assertEqual(main(['--data-dir',tmp,'--env-file',str(Path(tmp)/'.env')]),0)
            prompt.assert_called_once_with('Delete all 2 high-confidence duplicate scrobbles? [y/N] ')
            browser.assert_not_called()
            audit=json.loads(next((Path(tmp)/'logs').glob('*-audit.json')).read_text())
            self.assertEqual(len(audit['skipped_deletions']),2)
            self.assertEqual(audit['attempted_deletions'],[])

    def test_default_and_explicit_modes(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict('os.environ',clear=True):
            env = Path(tmp)/'.env'
            args = ['--env-file',str(env)]
            self.assertTrue(parse_args(args).delete_safe)
            self.assertTrue(parse_args(args+['--max-delete','200']).delete_safe)
            env.write_text('LASTFM_DEFAULT_MODE=dry-run')
            self.assertTrue(parse_args(args).dry_run)
            self.assertTrue(parse_args(args+['--delete-safe']).delete_safe)
            env.write_text('LASTFM_DEFAULT_MODE=delete-safe')
            self.assertTrue(parse_args(args).delete_safe)
            self.assertFalse(parse_args(args+['--dry-run']).delete_safe)
        for mode in ('--dry-run','--review','--check-browser','--login'):
            with self.subTest(mode=mode):
                args=parse_args([mode])
                self.assertFalse(args.delete_safe)
                self.assertTrue(getattr(args,mode[2:].replace('-','_')))

    def test_failed_api_verification_stops_batch(self):
        browser=FakeBrowser()
        @contextmanager
        def factory(*args): yield browser
        audit={'confirmed_deletions':[],'skipped_deletions':[]}
        with tempfile.TemporaryDirectory() as tmp, patch('lastfm_clean.browser_deletion',factory), \
                patch('lastfm_clean.fetch_scrobbles',return_value=ROWS),patch('lastfm_clean.time.sleep'):
            with self.assertRaises(CleanError):
                process_queue(detect_duplicates(ROWS)[0],ROWS,BASE,BASE+timedelta(days=1),
                              'u','secret',Path(tmp),audit,Path(tmp)/'audit.json')
        self.assertEqual(browser.clicks,[1])
        self.assertEqual(audit['confirmed_deletions'],[])


class VerificationDelayTests(unittest.TestCase):
    def verify(self, web, api):
        from unittest.mock import Mock
        browser=Mock()
        browser.snapshot.side_effect=web
        attempt={}
        with patch('lastfm_clean.fetch_scrobbles',side_effect=api) as fetch, patch('lastfm_clean.time.sleep') as sleep:
            verify_deletion(browser,ROWS[1],ROWS[0],ROWS,'u','secret',attempt,lambda:None)
        return attempt,browser,fetch,sleep

    def test_stale_website_is_polled_until_both_sources_agree(self):
        before=[entry(r) for r in ROWS]
        after=[entry(ROWS[0]),entry(ROWS[2])]
        attempt,browser,fetch,sleep=self.verify([before,before,after],[[ROWS[0]]]*3)
        self.assertEqual([c['website'] for c in attempt['verification_checks']],['unchanged','unchanged','verified'])
        browser.delete_prepared.assert_not_called()
        self.assertEqual(fetch.call_count,3)
        self.assertEqual(sleep.call_count,2)

    def test_stale_api_is_polled(self):
        after=[entry(ROWS[0]),entry(ROWS[2])]
        attempt,_,_,_=self.verify([after,after],[ROWS[:2],[ROWS[0]]])
        self.assertEqual([c['api'] for c in attempt['verification_checks']],['unchanged','verified'])

    def test_missing_original_aborts_without_waiting(self):
        with patch('lastfm_clean.time.sleep') as sleep:
            with self.assertRaisesRegex(CleanError,'Unexpected website'):
                self.verify([[entry(ROWS[2])]],[])
            sleep.assert_not_called()

    def test_unrelated_loss_is_not_treated_as_propagation_delay(self):
        with self.assertRaisesRegex(CleanError,'Unexpected website'):
            self.verify([[entry(ROWS[0])]],[])

    def test_permanently_unchanged_history_times_out(self):
        before=[entry(r) for r in ROWS]
        with self.assertRaisesRegex(CleanError,'timed out'):
            self.verify([before]*7,[ROWS[:2]]*7)

    def test_actual_batch_retries_reads_but_never_repeats_delete(self):
        class DelayedBrowser(FakeBrowser):
            def snapshot(self,target):
                if getattr(self,'stale_reads',0):
                    self.stale_reads-=1
                    return [entry(r) for r in self.before]
                return super().snapshot(target)
            def delete_prepared(self,prepared,target):
                self.before=list(self.rows)
                super().delete_prepared(prepared,target)
                self.stale_reads=2
        browser=DelayedBrowser()
        with patch('lastfm_clean.time.sleep'):
            DeletionTests().run_queue(browser)
        self.assertEqual(browser.clicks,[1,2])
        self.assertEqual([r.id for r in browser.rows],[0])


if __name__=='__main__': unittest.main()
