import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
from capture_signed_block_predecessors import capture
from genesis_checkpoint import checked, signed
from indexer import publish
from recovery import read


class PredecessorCaptureTests(unittest.TestCase):
    def test_interrupted_capture_keeps_completed_page_and_retries_at_next_tip(self):
        addresses = ['0:'+'a'*64,'0:'+'b'*64]
        tips = [{'wallet':wallet,'tx':str(index)*64,'lt':str(10+index),'state_after':'e'*64}
                for index,wallet in enumerate(addresses,1)]
        work = signed({'version':1,'master_digest':'master','target_timestamp':100,
                       'include_digest':'inclusion','pages':tips,'metadata':[]})
        calls = []

        def archival(_base, endpoint, params, _deadline):
            self.assertEqual(endpoint,'getTransactions')
            calls.append(params['address'])
            if calls == addresses:
                raise TimeoutError('simulated interruption')
            return {'ok':True,'result':[{'data':'fixture'}]}

        with TemporaryDirectory() as directory:
            archive = Path(directory)
            publish(work,archive/'predecessor-work.json')
            interrupted = capture(archive,10,legacy=archival,verify=lambda _page:None,master_digest='master',cutoff=100)
            self.assertEqual((interrupted['new_pages'],interrupted['remaining_pages']),(1,1))
            self.assertEqual(interrupted['errors'][0]['type'],'TimeoutError')
            initial_page, = (archive/'predecessor-pages').glob('*.json')
            initial_bytes = initial_page.read_bytes()
            resumed = capture(archive,10,legacy=archival,verify=lambda _page:None,master_digest='master',cutoff=101)
            self.assertEqual(calls,[*addresses,addresses[-1]])
            self.assertEqual((resumed['new_pages'],resumed['remaining_pages']),(1,0))
            self.assertEqual(initial_page.read_bytes(),initial_bytes)
            self.assertEqual(checked(read(initial_page))['tip'],tips[0])
            self.assertEqual(resumed['errors'],[])
