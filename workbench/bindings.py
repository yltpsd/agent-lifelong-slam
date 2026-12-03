"""Operator-reviewed map bindings using immutable observation correspondence."""
import json
import uuid
from pathlib import Path

from agent_runtime.common import RuntimeErrorA1, digest, require
from agent_runtime.storage_paths import StoragePaths
from memory_v2.geometry import compose, pose
from memory_v2.errors import MemoryErrorV2
from multisession.database import file_hash


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def asset(manifest, filename, name):
    return StoragePaths(filename).resolve(manifest[name],relative_to=filename.parent)


def review_snapshot(app, space, runtime, entity):
    """Describe candidates backed by the same immutable sensor observation."""
    memory = runtime.memory
    node = memory.entity(entity)
    memory.active(node)
    anchor_id = memory.memory.place_anchor(node['_path'])
    if anchor_id is None:
        return None
    binding = memory.anchors[str(anchor_id)]
    if binding['state'] not in ('NEEDS_REVIEW', 'ORPHAN'):
        return None
    pointer = app.coordinator(space).pointer()
    context = runtime.provider.read_context()
    snapshot = {
        'entity_uuid': entity, 'name': node['display_name'], 'anchor_id': anchor_id,
        'binding_revision': str(binding['binding_revision']), 'binding_state': binding['state'],
        'generation': pointer['generation'], 'map_revision': pointer['revision'],
        'map_context': {key: context.get(key) for key in
                        ('map_uuid','db_lineage','graph_revision','alignment_epoch','published_revision')},
        'candidates': [],
    }
    spec = pointer['map']
    if spec['kind'] != 'recorded':
        snapshot['reason'] = 'NO_RECORDED_CORRESPONDENCE'
        return snapshot
    filename = StoragePaths(app.root).resolve(spec['manifest'])
    manifest = read(filename)
    index_file = asset(manifest, filename, 'index')
    require(file_hash(index_file) == manifest['index_sha256'], 'MAP_VERSION_MISMATCH')
    current = read(index_file)
    require(current['sha256'] == manifest['database_sha256'], 'MAP_VERSION_MISMATCH')
    previous = None
    for candidate in filename.parent.glob('*_manifest.json'):
        try:
            source_manifest = read(candidate)
            if source_manifest.get('database_sha256') != binding['db_lineage']:
                continue
            source_index = asset(source_manifest, candidate, 'index')
            require(file_hash(source_index) == source_manifest['index_sha256'], 'MAP_VERSION_MISMATCH')
            value = read(source_index)
        except (ValueError, OSError):
            continue
        if value.get('sha256') == binding['db_lineage'] and isinstance(value.get('nodes'), dict):
            previous = value
            break
    if previous is None:
        snapshot['reason'] = 'SOURCE_CORRESPONDENCE_UNAVAILABLE'
        return snapshot
    source = previous['nodes'].get(str(binding['reference_node_id']))
    if not source or not source.get('has_scan'):
        snapshot['reason'] = 'SOURCE_OBSERVATION_UNAVAILABLE'
        return snapshot
    for key, row in current['nodes'].items():
        if not row.get('has_scan') or row['fingerprint'] != source['fingerprint']:
            continue
        target = runtime.provider.lookup_nodes(context, [key])[key]
        if not target or not target['trusted']:
            continue
        evidence = {
            'old_node_id': binding['reference_node_id'], 'new_node_id': int(key),
            'old_db_lineage': binding['db_lineage'], 'new_db_lineage': current['sha256'],
            'new_graph_revision': context['graph_revision'],
            'T_new_reference_old_reference': pose(), 'verified': True,
            'source_kind': 'recorded_maintenance', 'frame_fingerprint': row['fingerprint'],
            'basis': 'identical observation timestamp, scan, local transform and calibration',
        }
        evidence['evidence_id'] = digest(evidence)
        location = compose(target['pose'], binding['T_reference_place'])
        option = {
            'option_id': 'binding_' + digest([pointer['generation'], entity, key])[:24],
            'reference_node_id': int(key), 'location': location, 'evidence': evidence,
        }
        snapshot['candidates'].append(option)
    snapshot['candidates'].sort(key=lambda item: item['reference_node_id'])
    snapshot['reason'] = 'OPERATOR_BINDING_CONFIRMATION_REQUIRED'
    return snapshot


def public_review(snapshot):
    value = {key: val for key, val in snapshot.items() if key != 'map_context'}
    value['candidates'] = [
        {key: val for key, val in option.items() if key != 'evidence'}
        for option in snapshot['candidates']
    ]
    return value


def available_review(app, space, runtime, entity):
    try:
        return review_snapshot(app,space,runtime,entity)
    except (MemoryErrorV2,RuntimeErrorA1,OSError,ValueError) as error:
        node=runtime.memory.entity(entity)
        anchor=runtime.memory.memory.place_anchor(node['_path'])
        binding=runtime.memory.anchors.get(str(anchor))
        if not binding or binding['state'] not in ('NEEDS_REVIEW','ORPHAN'):
            return None
        return {'entity_uuid':entity,'name':node['display_name'],'anchor_id':anchor,
                'binding_revision':str(binding['binding_revision']),'binding_state':binding['state'],
                'map_revision':app.coordinator(space).pointer()['revision'],'candidates':[],
                'reason':getattr(error,'code','MAP_CORRESPONDENCE_UNAVAILABLE')}


def list_reviews(app, space, runtime):
    result = []
    for binding in runtime.memory.anchors.values():
        if binding['state'] not in ('NEEDS_REVIEW', 'ORPHAN'):
            continue
        snapshot = available_review(app, space, runtime, binding['entity_uuid'])
        if snapshot is None:
            continue
        value = public_review(snapshot)
        if snapshot['candidates']:
            value['form'] = app._form(space, 'binding', binding['entity_uuid'], digest(snapshot), snapshot)
        result.append(value)
    return result


def confirm(app, space, fields):
    require(set(fields) == {'form', 'option_id', 'request_id', 'note'}, 'INVALID_ARGUMENT')
    require(isinstance(fields['note'], str) and 0 < len(fields['note'].strip()) <= 1000, 'INVALID_ARGUMENT')
    try:
        request_id = str(uuid.UUID(fields['request_id']))
    except (ValueError, TypeError, AttributeError):
        raise RuntimeErrorA1('INVALID_ARGUMENT')
    fingerprint = digest([space, app.subject, fields])
    cached = app.db.execute('SELECT fingerprint,response FROM binding_confirmations WHERE id=?', (request_id,)).fetchone()
    if cached:
        require(cached['fingerprint'] == fingerprint, 'IDEMPOTENCY_KEY_REUSED')
        if cached['response']:
            return json.loads(cached['response'])
    form = app._form_row(fields['form'], space, 'binding')
    original = json.loads(form['data'])
    choice = next((row for row in original['candidates'] if row['option_id'] == fields['option_id']), None)
    require(choice is not None, 'INVALID_ARGUMENT')
    coordinator = app.coordinator(space)
    with coordinator.lease(original['generation']):
        runtime = app.runtime(space)
        memory = runtime.memory
        # A memory commit may precede saving the operator response. Retry the same
        # durable request before comparing the now-incremented binding revision.
        prior = memory.journal.results.get(request_id) if cached else None
        if prior is None:
            current = review_snapshot(app, space, runtime, original['entity_uuid'])
            require(current is not None and digest(current) == digest(original), 'STALE_BINDING_REVIEW')
        with app.db:
            app.db.execute('''INSERT OR IGNORE INTO binding_confirmations
                (id,fingerprint,response,principal,payload) VALUES(?,?,NULL,?,?)''',
                (request_id,fingerprint,app.subject,json.dumps(fields,ensure_ascii=False)))
        manifest_file = StoragePaths(app.root).resolve(coordinator.pointer()['map']['manifest'])
        manifest = read(manifest_file)
        require(file_hash(asset(manifest, manifest_file, 'database')) == manifest['database_sha256'], 'MAP_VERSION_MISMATCH')
        runtime.provider.register_migration(choice['evidence'])
        committed = memory.migrate_binding(original['entity_uuid'], choice['evidence'], request_id,
                                           int(original['binding_revision']))
        binding = committed['data']
        response = {
            'status': 'CONFIRMED', 'entity_uuid': original['entity_uuid'],
            'anchor_id': binding['anchor_id'], 'reference_node_id': binding['reference_node_id'],
            'binding_revision': binding['binding_revision'], 'map_revision': original['map_revision'],
            'request_id': request_id, 'navigation_dispatched': False,
        }
        with app.db:
            app.db.execute('UPDATE binding_confirmations SET response=? WHERE id=?',
                           (json.dumps(response), request_id))
        return response
