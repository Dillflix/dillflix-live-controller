"""Resolve shared city and server preferences against one player's local profiles."""
from .executor.models import ExecutorError
from .network_policy import city_key


def region_key(row):
    fields = [row.get(k) for k in ("country", "province", "city")]
    if all(isinstance(v, str) and v.strip() for v in fields):
        return tuple(city_key(v) for v in fields)
    return None


def host(row):
    name = row.get("server")
    return name.strip().lower().rstrip(".") if isinstance(name, str) else ""


def ranked_targets(matches, inventory, tried):
    """Preserve policy order. Never use a saved hostname as a connection command."""
    profiles = {}
    for p in inventory["locations"]:
        if (not isinstance(p, dict) or not isinstance(p.get("id"), str) or not p["id"]
                or p["id"] in profiles or (p.get("profile_uuid") is not None
                                          and not isinstance(p["profile_uuid"], str))):
            raise ExecutorError("prime_network_inventory", "Invalid or duplicate player VPN profile")
        if p["id"] != "direct":
            profiles[p["id"]] = p
    used = set(tried)
    hosts = {host(profiles[t]) for t in tried if t in profiles} - {""}
    uuids = {profiles[t].get("profile_uuid") for t in tried if t in profiles} - {None, ""}
    choices, missing, skipped = [], [], []
    for row in matches:
        anchor = row["target_id"]
        original = profiles.get(anchor, {})
        region = region_key(row.get("region") or original)
        # A legacy inventory without geographical metadata can authorize only
        # the exact original ID. A missing anchor can use a saved region.
        pool = [p for p in profiles.values() if
                (region and region_key(p) == region and (host(p) or p["id"] == anchor))
                or (not region and p["id"] == anchor)]
        order = row.get("server_order", [])
        rank = {name: n for n, name in enumerate(order)}
        pool.sort(key=lambda p: (rank.get(host(p), len(rank)), p["id"] != anchor, host(p), p["id"]))
        names = {host(p) for p in pool}
        for name in order:
            if name not in names:
                skipped.append(dict(location=anchor, server=name, reason="not_installed"))
        usable = False
        for p in pool:
            target, name, uid = p["id"], host(p), p.get("profile_uuid")
            if inventory.get("enabled") is False or p.get("routing_confirmed") is not True or (
                p.get("connectable", p.get("qualified")) is not True
            ):
                skipped.append(dict(location=anchor, target_id=target, server=name, reason="not_connectable"))
                continue
            usable = True
            if target in used or name in hosts or uid in uuids:
                continue
            used.add(target)
            if name:
                hosts.add(name)
            if uid:
                uuids.add(uid)
            choices.append(dict(location=anchor, target_id=target, server=name))
        if not usable and anchor not in tried:
            missing.append(anchor)
    if "direct" not in tried:
        choices.append(dict(location="direct", target_id="direct", server=None))
    return choices, missing, skipped
