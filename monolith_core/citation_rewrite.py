"""Pure copy-on-write rewrites of citation keys in JSON-shaped values."""


def renamed_citation_keys(data, remap):
    """Return ``data`` with every nested citation key renamed by ``remap``.

    Both scalar ``cite_key`` and list-valued ``cite_keys`` fields are
    handled at any depth.  The traversal is copy-on-write: when no key is
    renamed, the original object is returned unchanged.
    """
    if isinstance(data, list):
        out = None
        for index, item in enumerate(data):
            new = renamed_citation_keys(item, remap)
            if new is not item:
                if out is None:
                    out = list(data)
                out[index] = new
        return data if out is None else out
    if not isinstance(data, dict):
        return data
    out = None
    for name, value in data.items():
        new = renamed_citation_keys(value, remap)
        if new is not value:
            if out is None:
                out = dict(data)
            out[name] = new
    current = out if out is not None else data
    key = current.get("cite_key")
    keys = current.get("cite_keys")
    renamed = isinstance(key, str) and key in remap
    many = isinstance(keys, list) and any(
        isinstance(item, str) and item in remap for item in keys)
    if renamed or many:
        current = dict(current)
        if renamed:
            current["cite_key"] = remap[key]
        if many:
            current["cite_keys"] = [
                remap.get(item, item) if isinstance(item, str) else item
                for item in keys
            ]
    return current


__all__ = ("renamed_citation_keys",)
