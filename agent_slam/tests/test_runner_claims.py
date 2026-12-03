from pathlib import Path
import tempfile
import unittest
import uuid

from agent_runtime.common import RuntimeErrorA1
from workbench.core import Workbench


class DurableRunnerClaims(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)/'workbench';self.app=Workbench(self.root,True)
        self.cid=self.app.state()['conversation']['id']

    def tearDown(self):self.app.close()

    def queue(self,text='查询历史'):
        return self.app.enqueue(self.cid,text,False,str(uuid.uuid4()))['turn_id']

    def test_lost_claim_response_returns_same_job_and_replaces_only_transport_ticket(self):
        turn=self.queue();nonce=str(uuid.uuid4())
        one=self.app.claim_job(claim_id=nonce);two=self.app.claim_job(claim_id=nonce)
        self.assertEqual((one['job_id'],one['turn_id']),(two['job_id'],turn))
        self.assertNotEqual(one['ticket'],two['ticket'])
        with self.assertRaises(RuntimeErrorA1):self.app.ticket_turn(one['ticket'])
        self.assertEqual(self.app.ticket_turn(two['ticket']),turn)
        self.assertEqual(two['conversation_id'],self.cid)
        self.assertEqual(self.app.db.execute('SELECT COUNT(*) FROM jobs').fetchone()[0],1)

    def test_completed_claim_never_claims_a_later_turn_and_completion_is_idempotent(self):
        turn=self.queue();nonce=str(uuid.uuid4());job=self.app.claim_job(claim_id=nonce)
        first=self.app.complete_job(job['job_id'],'真实模型答复')
        self.assertEqual(first,self.app.complete_job(job['job_id'],'真实模型答复'))
        with self.assertRaises(RuntimeErrorA1):self.app.complete_job(job['job_id'],'不同答复')
        later=self.queue('下一轮')
        replay=self.app.claim_job(claim_id=nonce)
        self.assertEqual(replay['job_state'],'DONE');self.assertIsNone(replay['ticket'])
        self.assertEqual(replay['turn_id'],turn)
        self.assertEqual(self.app._turn(later)['state'],'QUEUED')

    def test_restart_does_not_reactivate_or_redispatch_a_previously_claimed_turn(self):
        self.queue();nonce=str(uuid.uuid4());job=self.app.claim_job(claim_id=nonce)
        self.app.close();self.app=Workbench(self.root,True)
        old=self.app.claim_job(claim_id=nonce)
        self.assertEqual(old['job_id'],job['job_id']);self.assertEqual(old['job_state'],'INTERRUPTED')
        self.assertIsNone(old['ticket'])
        runtime=self.app.runtime(self.app.conversation(self.cid)['space'])
        self.assertEqual(runtime.db.execute('SELECT COUNT(*) FROM actions').fetchone()[0],0)

    def test_empty_poll_waits_for_one_job_and_claim_key_cannot_change_target(self):
        nonce=str(uuid.uuid4());self.assertIsNone(self.app.claim_job(claim_id=nonce))
        turn=self.queue();job=self.app.claim_job(claim_id=nonce)
        self.assertEqual(job['turn_id'],turn)
        with self.assertRaises(RuntimeErrorA1):self.app.claim_job(turn_id=turn,claim_id=nonce)
