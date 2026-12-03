"""Finish an old task only from the original executor's terminal receipt."""
import json
import uuid

from agent_review.reconcile import ReceiptOnlyInspector, ReviewRuntime
from agent_runtime.common import digest, encode, require, RuntimeErrorA1
from agent_runtime.runtime import TERMINAL


def effect_session(payload):
    session=payload.get('executor_session',payload.get('simulator_run'))
    require(isinstance(session,str) and bool(session),'RECEIPT_CONFLICT')
    if 'executor_session' in payload and 'simulator_run' in payload:
        require(payload['executor_session']==payload['simulator_run'],'RECEIPT_CONFLICT')
    return session


def resolve(app, space, fields):
    require(set(fields)=={'action_id','request_id','note'},'INVALID_ARGUMENT')
    require(isinstance(fields['note'],str) and 0 < len(fields['note'].strip()) <= 1000,'INVALID_ARGUMENT')
    try:
        request_id=str(uuid.UUID(fields['request_id']))
    except (ValueError,TypeError,AttributeError):
        raise RuntimeErrorA1('INVALID_ARGUMENT')
    fingerprint=digest([space,app.subject,fields])
    cached=app.db.execute('SELECT * FROM stack_unknown_resolutions WHERE id=?',(request_id,)).fetchone()
    if cached:
        require(cached['fingerprint']==fingerprint,'IDEMPOTENCY_KEY_REUSED')
        if cached['response']:
            return json.loads(cached['response'])
    item=app.db.execute('SELECT * FROM stack_unknown_effects WHERE action_id=?',(fields['action_id'],)).fetchone()
    require(item is not None,'REVIEW_NOT_FOUND')
    old=app.db.execute('SELECT id FROM stack_unknown_resolutions WHERE action_id=?',(fields['action_id'],)).fetchone()
    require(old is None or old['id']==request_id,'REVIEW_ALREADY_DECIDED')
    with app.coordinator(space).lease():
        runtime=app.runtime(space)
        action=runtime.db.execute('SELECT * FROM actions WHERE id=? AND task_id=?',
                                 (item['action_id'],item['task_id'])).fetchone()
        require(action is not None,'RECEIPT_CONFLICT')
        effect=runtime.inspector.db.execute('SELECT * FROM effects WHERE id=?',(item['action_id'],)).fetchone()
        require(effect is not None and effect['goal_uuid']==item['goal_uuid'] and effect['dispatches']==1
                and effect['fingerprint']==digest(json.loads(action['payload'])),'RECEIPT_CONFLICT')
        receipt=runtime.inspector.query(item['action_id'])
        require(receipt is not None and receipt['state'] in TERMINAL,'RECEIPT_UNAVAILABLE')
        status={'SUCCEEDED':4,'CANCELLED':5,'FAILED':6}[receipt['state']]
        result=receipt.get('result') or {}
        require(receipt.get('evidence_class')==runtime.inspection_evidence and result.get('nav2_status')==status
                and effect_session(result)==item['old_run'] and isinstance(result.get('text'),str),
                'RECEIPT_CONFLICT')
        if runtime.inspection_evidence=='NAV2_SIM':
            require(result.get('goal_uuid')==item['goal_uuid'] and result.get('equipment_observed') is False,
                    'RECEIPT_CONFLICT')
        # Freeze the source receipt before advancing either persistent store.
        if cached:
            require(json.loads(cached['receipt'])==receipt,'RECEIPT_CONFLICT')
        with app.db:
            app.db.execute('''INSERT OR IGNORE INTO stack_unknown_resolutions
                (id,action_id,fingerprint,receipt,response,principal,payload) VALUES(?,?,?,?,NULL,?,?)''',
                (request_id,item['action_id'],fingerprint,encode(receipt),app.subject,encode(fields)))
        task=runtime.task(item['task_id'])
        if task['state'] not in TERMINAL:
            if receipt['state']=='SUCCEEDED':
                with runtime.db:
                    if not task.get('review_adoption') and not task.get('memory_request_id'):
                        require(task['state']=='RECOVERING' and task['action_id'] in (None,item['action_id']), 'REVIEW_STATE_CHANGED')
                        if task['action_id'] is None:
                            require(any(digest(part)==digest(receipt) for part in task['partial_results']), 'RECEIPT_CONFLICT')
                        else:
                            task['partial_results'].append(receipt)
                            task['action_id']=None
                            runtime._save(task,'late_terminal_receipt_received')
                ReviewRuntime.adopt_completion(runtime,item['task_id'],item['action_id'],request_id,
                                               digest(receipt),result['text'])
                inspector=runtime.inspector
                runtime.inspector=ReceiptOnlyInspector(inspector,item['action_id'],digest(receipt))
                try:
                    completed=runtime.run_until_wait(item['task_id'])
                finally:
                    runtime.inspector=inspector
            elif receipt['state']=='FAILED':
                with runtime.db:
                    require(task['state']=='RECOVERING','REVIEW_STATE_CHANGED')
                    task['error']='SIM_NAVIGATION_FAILED'
                    task['partial_results'].append(receipt)
                    runtime.db.execute('UPDATE actions SET state=?,receipt=? WHERE id=?',('FAILED',encode(receipt),item['action_id']))
                    runtime.db.execute('UPDATE outbox SET state=?,receipt=? WHERE id=?',('ACKNOWLEDGED',encode(receipt),item['action_id']))
                    runtime._move(task,'reconciled_inflight')
                    runtime._move(task,'confirmed_failure')
                completed=runtime._public_task(task)
            else:
                with runtime.db:
                    require(task['state']=='RECOVERING','REVIEW_STATE_CHANGED')
                    task['cancel_requested']=True
                    runtime._move(task,'reconciled_cancel')
                completed=runtime.run_until_wait(item['task_id'])
        else:
            completed=runtime._public_task(task)
        require(completed['state']==receipt['state'],'REVIEW_COMMIT_PENDING')
        response={'status':'RESOLVED','action_id':item['action_id'],'task_id':item['task_id'],
                  'terminal_state':completed['state'],'result_known':True,'result':completed['result'],
                  'goal_uuid':item['goal_uuid'],'request_id':request_id,'navigation_dispatched':False}
        with app.db:
            app.db.execute("UPDATE stack_unknown_effects SET status='RESOLVED' WHERE action_id=?",(item['action_id'],))
            app.db.execute('UPDATE stack_unknown_resolutions SET response=? WHERE id=?',(encode(response),request_id))
        return response
