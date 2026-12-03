"""Persistent TEST_FIXTURE adapter. Its separate database models external receipts."""
import json
import sqlite3
from pathlib import Path
from .common import require, encode, digest


class SimulatedInspector:
    kind = 'TEST_FIXTURE'
    idempotent = True

    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS effects(id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, state TEXT NOT NULL, result TEXT)')
        self.db.commit()
        self.available = True
        self.receipts_visible = True

    def submit(self, action_id, payload):
        require(self.available, 'CAPABILITY_UNAVAILABLE')
        old = self.db.execute('SELECT fingerprint FROM effects WHERE id=?', (action_id,)).fetchone()
        if old:
            require(old[0] == digest(payload), 'IDEMPOTENCY_KEY_REUSED')
        else:
            with self.db:
                self.db.execute('INSERT INTO effects VALUES(?,?,?,NULL)', (action_id, digest(payload), 'RUNNING'))
        return self.query(action_id)

    def query(self, action_id):
        if not self.available or not self.receipts_visible:
            return None
        row = self.db.execute('SELECT state,result FROM effects WHERE id=?', (action_id,)).fetchone()
        if not row:
            return {'action_id': action_id, 'state': 'NOT_FOUND'}
        return {'action_id': action_id, 'state': row[0], 'evidence_class': self.kind,
                'result': json.loads(row[1]) if row[1] else None}

    def complete_for_test(self, action_id, text='Simulated inspection result; no physical observation.'):
        """Trusted fixture driver, deliberately absent from the seven model tools."""
        row = self.db.execute('SELECT state FROM effects WHERE id=?', (action_id,)).fetchone()
        require(row and row[0] == 'RUNNING', 'REVISION_CONFLICT')
        with self.db:
            self.db.execute('UPDATE effects SET state=?,result=? WHERE id=?',
                            ('SUCCEEDED', encode({'text': text, 'evidence_class': self.kind}), action_id))

    def cancel(self, action_id):
        receipt = self.query(action_id)
        if receipt is None:
            return None
        if receipt['state'] == 'RUNNING':
            with self.db:
                self.db.execute('UPDATE effects SET state=? WHERE id=?', ('CANCELLED', action_id))
        return self.query(action_id)

    def effect_count(self):
        return self.db.execute('SELECT COUNT(*) FROM effects').fetchone()[0]

    def close(self):
        self.db.close()
