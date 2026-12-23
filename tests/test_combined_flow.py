from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch
from lastfm_clean import Scrobble, CleanError, main


class CombinedFlowTests(unittest.TestCase):
    def run_flow(self, answers, args=('--delete-safe',), mixed=True, fail_safe=False):
        now=datetime.now(timezone.utc)-timedelta(hours=2)
        # Same streak spans both phases: review must use history minus the safe deletion.
        offsets=(0,30,1000) if mixed else (0,1000)
        rows=[Scrobble(i,'Artist','Track','Album',now+timedelta(seconds=s)) for i,s in enumerate(offsets)]
        calls=[]
        def process(queue,current,start,end,user,key,profile,audit,path,check_only=False):
            calls.append(([c.delete_id for c in queue],[r.id for r in current]))
            if fail_safe: raise CleanError('Simulated verification failure')
            if not check_only:
                for c in queue:
                    audit['confirmed_deletions'].append({'candidate':asdict(c)})
        with tempfile.TemporaryDirectory() as tmp, \
                patch('lastfm_clean.fetch_scrobbles',return_value=rows) as fetch, \
                patch('lastfm_clean.process_queue',side_effect=process), \
                patch('builtins.input',side_effect=answers) as prompt, \
                patch.dict('os.environ',{'LASTFM_DEFAULT_MODE':'dry-run','LASTFM_USERNAME':'example','LASTFM_API_KEY':'secret'}):
            result=main(['--data-dir',tmp,*args])
            audit=json.loads(next((Path(tmp)/'logs').glob('*-audit.json')).read_text())
        self.assertEqual(fetch.call_count,1)
        return result,calls,prompt,audit

    def test_safe_then_review_uses_updated_history_and_combined_audit(self):
        status,calls,prompt,audit=self.run_flow(['y','y','y'])
        self.assertEqual(status,0)
        self.assertEqual(calls,[([1],[0,1,2]),([2],[0,2])])
        self.assertEqual(prompt.call_args_list[1].args,('Review 1 ambiguous duplicate candidates now? [y/N] ',))
        self.assertEqual(len(audit['proposed_deletions']),2)
        self.assertEqual(len(audit['confirmed_deletions']),2)
        self.assertEqual(audit['skipped_deletions'],[])

    def test_review_offered_when_no_safe_candidates(self):
        status,calls,prompt,_=self.run_flow(['y','y'],mixed=False)
        self.assertEqual(status,0)
        self.assertEqual(calls,[([1],[0,1])])
        self.assertEqual(prompt.call_count,2)

    def test_declining_review_opens_no_review_browser(self):
        status,calls,_,audit=self.run_flow([''],mixed=False)
        self.assertEqual(status,0)
        self.assertEqual(calls,[])
        self.assertEqual(audit['skipped_deletions'][0]['reason'],'User declined manual review')

    def test_total_cap_applies_across_both_phases(self):
        status,calls,_,audit=self.run_flow(['y','y','y'],args=['--delete-safe','--max-delete','1'])
        self.assertEqual(status,2)
        self.assertEqual(calls,[([1],[0,1,2])])
        self.assertEqual(len(audit['confirmed_deletions']),1)

    def test_safe_failure_never_prompts_for_review(self):
        status,calls,prompt,_=self.run_flow(['y'],fail_safe=True)
        self.assertEqual(status,2)
        self.assertEqual(prompt.call_count,1)
        self.assertEqual(len(calls),1)

    def test_configured_dry_run_never_prompts_or_deletes(self):
        status,calls,prompt,audit=self.run_flow([],args=())
        self.assertEqual(status,0)
        self.assertEqual(audit['mode'],'dry-run')
        self.assertEqual(calls,[])
        prompt.assert_not_called()

    def test_dry_run_never_prompts(self):
        status,calls,prompt,_=self.run_flow([],args=['--dry-run'])
        self.assertEqual(status,0)
        self.assertEqual(calls,[])
        prompt.assert_not_called()

    def test_declining_safe_still_offers_manual_review(self):
        status,calls,_,_=self.run_flow(['n','y','y'])
        self.assertEqual(status,0)
        self.assertEqual(calls,[([2],[0,1,2])])
