"""Business argument requirements shared by CLI help and MCP tool descriptions."""
REQUIRED = {
    'create_entity':['slug','kind','display_name'],
    'update_entity':['entity_uuid','expected_entity_revision','fields'],
    'rename_entity':['entity_uuid','expected_entity_revision'],
    'reparent_entity':['entity_uuid','parent_uuid','expected_entity_revision','expected_parent_revision'],
    'retire_entity':['entity_uuid','expected_entity_revision'],
    'list_entities':[], 'find_entities':['query'],
    'save_place':['entity_uuid','expected_entity_revision','sample_time_ns'],
    'resolve_place':['entity_uuid'],
    'append_observation':['entity_uuid','result'],
    'retract_observation':['entity_uuid','target_event_id'],
    'query_observations':['entity_uuid'],
    'write_notes':['entity_uuid','expected_note_hash','text'],
    'put_procedure':['entity_uuid','slug','text'],
    'review_procedure':['procedure_uuid','expected_revision','expected_hash','decision'],
    'read_context':['entity_uuid'],
    'create_memory_snapshot':['expected_memory_revision'],
    'refresh_index':['expected_memory_revision'],
    'import_memory':['staging_import_id','source_schema','expected_memory_revision'],
}


def arguments_schema(operation):
    properties={key:{'type':'object' if key=='fields' else 'string'} for key in REQUIRED[operation]}
    for key in properties:
        if key.endswith('_uuid'): properties[key]['format']='uuid'
        if key.endswith('_revision') or key.endswith('_ns'): properties[key]['pattern']='^[0-9]+$'
    if 'result' in properties: properties['result']['enum']=['seen','not_observed','absent']
    properties.update({'limit':{'type':'integer','minimum':1,'maximum':100},'cursor':{'type':'string'}})
    return {'type':'object','properties':properties,'required':REQUIRED[operation],
            'additionalProperties':True,'description':'v1.1 business arguments. Exact UUID/path selectors; timestamps and revisions are decimal strings.'}
