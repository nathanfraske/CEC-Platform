"""Exact, same-layer ideal-contact constraints for physical resistor graphs.

This implements the selected ideal-pad boundary model, not a claim that actual
pad metal, joints or barrels have zero resistance. Physical links stay intact;
only explicitly supplied contact faces share an electrical degree of freedom.
"""
import numpy as np


MODEL = 'exact_same_layer_equipotential'
VERSION = 1
MODEL_KEYS = ('contact_model', 'contact_model_version', 'node_to_dof', 'contact_dof_count')


def contact_dofs(nodes, node_of, pad_cells_by_ref):
    """Deterministic union of supplied faces, independently on each layer.

    No dense N-by-N matrix and no fictitious vertical conductance. Union roots
    use the lowest original node index, so duplicate/order permutations agree.
    """
    parent = np.arange(len(nodes), dtype=np.int64)
    if not pad_cells_by_ref:
        return parent
    merged = False

    def root(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = int(parent[a])
        return a

    for cells in (pad_cells_by_ref or {}).values():
        bases = {}
        for layer, cell in cells:
            index = node_of.get((layer, cell))
            if index is None:
                continue
            if layer not in bases:
                bases[layer] = index
                continue
            a, b = root(bases[layer]), root(index)
            if a != b:
                parent[max(a, b)] = min(a, b)
                merged = True
    if not merged:
        return parent
    # Flatten and relabel without sorting/copying the full physical graph.
    while True:
        compressed = parent[parent]
        if np.array_equal(compressed, parent):
            break
        parent = compressed
    roots = parent == np.arange(len(nodes))
    labels = np.cumsum(roots, dtype=np.int64) - 1
    return labels[parent]


def metadata(node_to_dof):
    return dict(contact_model=MODEL, contact_model_version=VERSION,
        node_to_dof=node_to_dof,
        contact_dof_count=int(node_to_dof.max()) + 1 if len(node_to_dof) else 0)


def reduce_rhs(physical_rhs, node_to_dof, count):
    return np.bincount(node_to_dof, weights=physical_rhs, minlength=count)


def validate_contact_model(record):
    """Reject old/ambiguous checkpoints instead of guessing an identity map."""
    if any(key not in record for key in MODEL_KEYS):
        raise ValueError('thermal_exact_contact_model_required')
    if (record['contact_model'] != MODEL or type(record['contact_model_version']) is not int
            or record['contact_model_version'] != VERSION):
        raise ValueError('thermal_exact_contact_model_invalid')
    nodes = np.asarray(record['nodes'])
    mapping, count = record['node_to_dof'], record['contact_dof_count']
    if (nodes.ndim != 2 or nodes.shape[1] != 2 or nodes.dtype.kind not in 'iu'
            or not isinstance(mapping, np.ndarray) or mapping.dtype != np.dtype('int64')
            or mapping.shape != (len(nodes),) or type(count) is not int
            or count < 1 or count > len(nodes) or np.any(mapping < 0)
            or np.any(mapping >= count)):
        raise ValueError('thermal_exact_contact_mapping_invalid')
    sizes = np.bincount(mapping, minlength=count)
    if np.any(sizes == 0):
        raise ValueError('thermal_exact_contact_mapping_invalid')
    # Sharing a DOF between physical layers would silently bypass a barrel.
    if count < len(nodes):
        low = np.full(count, np.iinfo(np.int64).max, dtype=np.int64)
        high = np.full(count, np.iinfo(np.int64).min, dtype=np.int64)
        np.minimum.at(low, mapping, nodes[:, 0])
        np.maximum.at(high, mapping, nodes[:, 0])
        if np.any(low != high):
            raise ValueError('thermal_exact_contact_cross_layer_mapping_invalid')
    ties = record.get('pad_tie_resistance', record.get('pad_tie_links', ()))
    if len(ties):
        raise ValueError('thermal_exact_contacts_cannot_have_finite_ties')
    return mapping, count
