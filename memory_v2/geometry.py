"""SE(3) and deterministic offline provider; no RTAB/ROS implementation."""
import copy
import math
from .errors import require


def pose(xyz=(0, 0, 0), quat=(0, 0, 0, 1)):
    return {'translation_xyz_m': list(xyz), 'quaternion_xyzw': list(quat)}


def validate(p):
    require(isinstance(p, dict), 'SCHEMA_CONFLICT', 'pose must be an object')
    t, q = p.get('translation_xyz_m'), p.get('quaternion_xyzw')
    require(isinstance(t, list) and len(t) == 3 and isinstance(q, list) and len(q) == 4,
            'SCHEMA_CONFLICT', 'pose dimensions')
    require(all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                for v in t + q), 'SCHEMA_CONFLICT', 'nonfinite pose')
    require(abs(sum(v*v for v in q)-1) <= 1e-6, 'SCHEMA_CONFLICT', 'quaternion must be unit length')
    return copy.deepcopy(p)


def qmul(a, b):
    x, y, z, w = a; X, Y, Z, W = b
    return [w*X+x*W+y*Z-z*Y, w*Y-x*Z+y*W+z*X,
            w*Z+x*Y-y*X+z*W, w*W-x*X-y*Y-z*Z]


def rotate(q, v):
    return qmul(qmul(q, list(v)+[0]), [-q[0], -q[1], -q[2], q[3]])[:3]


def compose(a, b):
    a, b = validate(a), validate(b)
    r = rotate(a['quaternion_xyzw'], b['translation_xyz_m'])
    return pose([x+y for x,y in zip(a['translation_xyz_m'], r)],
                qmul(a['quaternion_xyzw'], b['quaternion_xyzw']))


def inverse(a):
    a = validate(a); q = a['quaternion_xyzw']; q = [-q[0], -q[1], -q[2], q[3]]
    return pose(rotate(q, [-x for x in a['translation_xyz_m']]), q)


class FakeGeometryProvider:
    """Fixtures are supplied explicitly; unavailable by default."""
    def __init__(self, context=None, nodes=None):
        self.context = copy.deepcopy(context)
        self.nodes = copy.deepcopy(nodes or {})
        self.available = context is not None
        self.snapshots = {}

    def read_context(self, view='current', expected=None, snapshot_id=None):
        if view == 'snapshot':
            require(snapshot_id in self.snapshots, 'NOT_FOUND', 'geometry snapshot missing')
            c, _ = self.snapshots[snapshot_id]
        else:
            require(view == 'current', 'SCHEMA_CONFLICT')
            require(self.available and self.context is not None, 'GEOMETRY_UNAVAILABLE')
            c = self.context
        if expected:
            for k, v in expected.items():
                if k not in ('map_uuid','db_lineage','published_revision','graph_revision','alignment_epoch','pose_stamp_ns'): continue
                require(str(c.get(k)) == str(v), 'MAP_VERSION_MISMATCH', k)
        c = copy.deepcopy(c)
        c['view'] = view; c['snapshot_id'] = snapshot_id
        return c

    def assert_context(self, c):
        if c['view'] == 'snapshot':
            require(c['snapshot_id'] in self.snapshots, 'CONTEXT_CHANGED')
            return
        require(self.available, 'GEOMETRY_UNAVAILABLE')
        for k in ('map_uuid','db_lineage','graph_revision','published_revision','alignment_epoch','pose_stamp_ns'):
            require(c.get(k) == self.context.get(k), 'CONTEXT_CHANGED', k)

    def lookup_nodes(self, c, ids):
        self.assert_context(c)
        nodes = self.snapshots[c['snapshot_id']][1] if c['view'] == 'snapshot' else self.nodes
        return {str(i): copy.deepcopy(nodes.get(str(i))) for i in ids}

    def select_reference(self, c, sample_ns):
        self.assert_context(c)
        policy = c.get('policy')
        require(policy is not None, 'POLICY_NOT_READY')
        require(c.get('localization_valid'), 'POSE_STALE')
        require(abs(int(sample_ns)-int(c['pose_stamp_ns'])) <= int(policy['max_pose_age_ns']), 'POSE_STALE')
        key = str(c['reference_node_id'])
        node = self.lookup_nodes(c, [key])[key]
        require(node is not None, 'ANCHOR_ORPHAN')
        require(node.get('trusted', False), 'NEEDS_REVIEW')
        return key, node

    def verify_approach(self, c, approach):
        self.assert_context(c); validate(approach)
        return bool(c['view'] == 'current' and c.get('localization_valid')
                    and c.get('approach_verified') and not c.get('candidate'))

    def prepare_migration(self, binding, c, correspondence):
        self.assert_context(c)
        require(correspondence.get('old_db_lineage') == binding['db_lineage'] and
                str(correspondence.get('old_node_id')) == str(binding['reference_node_id']) and
                correspondence.get('new_db_lineage') == c['db_lineage'] and
                correspondence.get('verified') is True and correspondence.get('evidence_id'), 'NEEDS_REVIEW')
        node_id = str(correspondence['new_node_id'])
        node = self.lookup_nodes(c, [node_id])[node_id]
        require(node is not None and node.get('trusted'), 'ANCHOR_ORPHAN')
        relative = compose(validate(correspondence['T_new_reference_old_reference']), binding['T_reference_place'])
        return node_id, relative

    def freeze(self, snapshot_id):
        if self.available:
            self.snapshots[snapshot_id] = (copy.deepcopy(self.context), copy.deepcopy(self.nodes))


def fixture_provider():
    return FakeGeometryProvider({
        'map_uuid':'map-a', 'db_lineage':'lineage-a', 'graph_revision':'1',
        'published_revision':'1', 'alignment_epoch':'1', 'pose_stamp_ns':'1800000000000000000',
        'reference_node_id':101, 'robot_pose':pose((1,2,3)), 'localization_valid':True,
        'approach_verified':True, 'policy':{'max_pose_age_ns':'500000000','max_offset_m':3.0}},
        {'101':{'pose':pose(), 'trusted':True}})
