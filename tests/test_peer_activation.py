import gzip
import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from genesis_checkpoint import signed
from indexer import publish


class PeerActivationTests(unittest.TestCase):
    def test_recovers_identity_only_with_the_exact_activation_account_state(self):
        from peer_activation import recover, verify

        fixture = Path(__file__).parent/'fixtures'/'peer-activation-preimage.json.gz'
        value = json.loads(gzip.decompress(fixture.read_bytes()))
        wallet, master, activation = (value[key] for key in ('wallet','master_digest','activation'))
        record = {'version':1,'wallet':wallet,'master_digest':master,
                  'activation_page_digest':activation['page_digest'],
                  'activation_tx':activation['row']['tx'],'state_boc':value['state_boc']}
        result = verify(signed(record),wallet,activation,master)
        self.assertEqual(result['owner_candidate'],value['expected_owner'])
        self.assertEqual(result['recipient_tx'],activation['row']['tx'])
        with self.assertRaisesRegex(ValueError,'state hash differs'):
            verify(signed(record),wallet,{**activation,'row':{**activation['row'],'state_after':'00'*32}},master)
        with self.assertRaisesRegex(ValueError,'checkpoint identity mismatch'):
            verify(signed({**record,'activation_page_digest':'11'*32}),wallet,activation,master)
        with TemporaryDirectory() as directory:
            archive = Path(directory)
            publish(signed(record),archive/(wallet.replace(':','_')+'.json'))
            prefixes = {wallet:{'complete':True,'activation_observations':[{'replay_input':activation}]}}
            def offline(*args, **kwargs):
                self.fail('Replaying an archived activation should not contact a provider')
            identities, status = recover(archive,prefixes,master,30,{},alternate=offline,legacy=offline)
            self.assertEqual(identities,{wallet:result})
            self.assertEqual(status['attempted'],0)
