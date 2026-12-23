from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import tempfile
import unittest
from unittest.mock import patch

from lastfm_clean import (Scrobble, Candidate, CleanError, detect_duplicates,
                          fetch_scrobbles, validate_queue, main, normalize)

BASE = datetime(2026, 9, 14, tzinfo=timezone.utc)


def history(entries):
    return [Scrobble(i, artist, track, 'Album', BASE+timedelta(seconds=seconds))
            for i,(seconds,artist,track) in enumerate(entries)]


class DetectionTests(unittest.TestCase):
    def test_conservative_normalization(self):
        self.assertEqual(normalize('  BÉYONCÉ '), normalize('be\u0301yonce\u0301'))
        self.assertNotEqual(normalize('Track (Remix)'),normalize('Track'))
        self.assertNotEqual(normalize('A-B'),normalize('A B'))

    def test_threshold_and_streak_original(self):
        rows = history([(0,'A','T'),(600,' a ','t'),(1201,'A','T')])
        candidates,_ = detect_duplicates(rows)
        self.assertEqual([(c.keep_id,c.delete_id,c.confidence,c.gap_seconds) for c in candidates],
                         [(0,1,'HIGH',600),(0,2,'REVIEW',601)])

    def test_nonadjacent_and_versions(self):
        rows = history([(0,'A','T'),(2,'A','T (Live)'),(4,'A','T'),(5,'B','T')])
        self.assertEqual(detect_duplicates(rows),([],[]))

    def test_identical_timestamps_review(self):
        candidates,_ = detect_duplicates(history([(0,'A','T'),(0,'A','T')]))
        self.assertEqual(candidates[0].confidence,'REVIEW')

    def test_interleaved_album(self):
        rows = history([(0,'A','one'),(2,'A','one'),(240,'A','two'),
                        (242,'A','two'),(480,'A','three'),(482,'A','three')])
        candidates,runs = detect_duplicates(rows)
        self.assertEqual(len(candidates),3)
        self.assertEqual(runs[0].offsets_seconds,(2,2,2))
        self.assertEqual(runs[0].delete_ids,(1,3,5))
        self.assertEqual(runs[0].confidence,'HIGH')

    def test_offset_drift_does_not_form_album_run(self):
        rows = history([(0,'A','one'),(2,'A','one'),(240,'A','two'),
                        (249,'A','two'),(480,'A','three'),(482,'A','three')])
        self.assertEqual(detect_duplicates(rows)[1],[])

    def test_contiguous_album_replay_is_review(self):
        rows = history([(0,'A','one'),(240,'A','two'),(480,'A','three'),
                        (720,'A','one'),(960,'A','two'),(1200,'A','three')])
        candidates,runs = detect_duplicates(rows)
        self.assertEqual(len(runs),1)
        self.assertEqual(len(candidates),3)
        self.assertTrue(all(c.confidence=='REVIEW' for c in candidates))

    def test_long_streak_retains_first(self):
        rows = history([(i*10,'A','T') for i in range(6)])
        candidates,_ = detect_duplicates(list(reversed(rows)))
        self.assertEqual([c.keep_id for c in candidates],[0]*5)
        self.assertEqual([c.delete_id for c in candidates],list(range(1,6)))

    def test_no_history(self):
        self.assertEqual(detect_duplicates([]),([],[]))


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.rows = history([(0,'A','T'),(10,'A','T'),(20,'A','T')])
        self.candidates,_ = detect_duplicates(self.rows)

    def validate(self,queue,maximum=100,safe=True):
        return validate_queue(queue,self.rows,BASE,BASE+timedelta(days=7),maximum,safe)

    def test_deduplicate_queue(self):
        self.assertEqual(len(self.validate(self.candidates*2)),2)

    def test_limit_aborts(self):
        with self.assertRaises(CleanError): self.validate(self.candidates,1)

    def test_never_delete_original(self):
        with self.assertRaises(CleanError):
            self.validate(self.candidates+[Candidate(1,0,'HIGH','bad',10)])

    def test_outside_window_aborts(self):
        with self.assertRaises(CleanError):
            validate_queue(self.candidates,self.rows,BASE+timedelta(seconds=1),
                           BASE+timedelta(days=7),100,True)

    def test_review_not_safe(self):
        with self.assertRaises(CleanError): self.validate([Candidate(0,1,'REVIEW','test',10)])

    def test_ambiguous_identity_aborts(self):
        rows = history([(0,'A','T'),(0,'A','T')])
        candidates,_ = detect_duplicates(rows)
        with self.assertRaises(CleanError):
            validate_queue(candidates,rows,BASE,BASE+timedelta(days=7),100,False)


class Response:
    status_code = 200
    def __init__(self,data): self.data=data
    def json(self): return self.data


class Session:
    def __init__(self,responses): self.responses=iter(responses); self.params=[]
    def get(self,url,**kwargs):
        self.params.append(kwargs['params'].copy())
        return Response(next(self.responses))


def api_row(seconds):
    return {'artist':{'#text':'Artist'},'name':'Track','album':{'#text':'Album'},
            'date':{'uts':str(int((BASE+timedelta(seconds=seconds)).timestamp()))}}


def api_page(page,pages,total,rows):
    return {'recenttracks':{'@attr':{'page':str(page),'totalPages':str(pages),'total':str(total)},'track':rows}}


class FetchTests(unittest.TestCase):
    def test_pagination_window_nowplaying_and_chronological_order(self):
        session=Session([api_page(1,2,4,[{'@attr':{'nowplaying':'true'}},api_row(20),api_row(10)]),
                         api_page(2,2,4,[api_row(0),api_row(-1)])])
        rows=fetch_scrobbles('user','secret',BASE,BASE+timedelta(days=7),session)
        self.assertEqual([r.timestamp for r in rows],[BASE,BASE+timedelta(seconds=10),BASE+timedelta(seconds=20)])
        self.assertEqual([p['page'] for p in session.params],[1,2])
        self.assertEqual(session.params[0]['to'],session.params[1]['to'])

    def test_changed_pagination_rejected(self):
        session=Session([api_page(1,2,2,[api_row(10)]),api_page(2,2,3,[api_row(0)])])
        with self.assertRaises(CleanError): fetch_scrobbles('u','s',BASE,BASE+timedelta(days=7),session)

    def test_count_mismatch_rejected(self):
        with self.assertRaises(CleanError):
            fetch_scrobbles('u','s',BASE,BASE+timedelta(days=7),Session([api_page(1,1,2,[api_row(0)])]))

    def test_api_error_is_redacted(self):
        with self.assertRaises(CleanError) as error:
            fetch_scrobbles('u','SECRET',BASE,BASE,Session([{'error':10,'message':'SECRET'}]))
        self.assertNotIn('SECRET',str(error.exception))

    def test_empty_history(self):
        self.assertEqual(fetch_scrobbles('u','s',BASE,BASE,Session([api_page(1,0,0,[])])),[])


class CliTests(unittest.TestCase):
    def test_dry_run_creates_backup_and_audit(self):
        with tempfile.TemporaryDirectory() as directory, patch('lastfm_clean.fetch_scrobbles',return_value=[]), \
                patch.dict('os.environ',{'LASTFM_USERNAME':'example','LASTFM_API_KEY':'SECRET'}):
            self.assertEqual(main(['--dry-run','--data-dir',directory]),0)
            files=list((Path(directory)/'logs').glob('*.json'))
            self.assertEqual(len(files),2)
            self.assertTrue(all('SECRET' not in f.read_text() for f in files))

    def test_empty_delete_queue_does_not_open_browser(self):
        with tempfile.TemporaryDirectory() as directory, patch('lastfm_clean.fetch_scrobbles',return_value=[]), \
                patch('lastfm_clean.login') as browser, \
                patch.dict('os.environ',{'LASTFM_USERNAME':'example','LASTFM_API_KEY':'SECRET'}):
            self.assertEqual(main(['--delete-safe','--data-dir',directory]),0)
            browser.assert_not_called()
            audit=json.loads(next((Path(directory)/'logs').glob('*-audit.json')).read_text())
            self.assertEqual(audit['confirmed_deletions'],[])
            self.assertEqual(audit['errors'],[])


if __name__ == '__main__': unittest.main()
