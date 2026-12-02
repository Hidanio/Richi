"""Edit the shared catalog card inside the caller's write transaction."""

from . import output
from .artifact_objects import ID
from .artifacts import projects
from .errors import ArtifactError


def update(catalog, args):
    api, conn = catalog.api, catalog.conn
    if not ID.fullmatch(args.id):
        raise ArtifactError("invalid_reference", "Expected an artifact ID")
    entity_id = "artifact:" + args.id
    memberships = projects(conn, entity_id)
    project = catalog.project or args.project
    if not memberships or (project is not None and project not in memberships):
        raise ArtifactError("not_found", "Artifact not found")

    add = set(api.string_list(args.add or [], "tags to add"))
    remove = set(api.string_list(args.remove or [], "tags to remove"))
    if not (add or remove) or add & remove:
        raise ArtifactError("invalid_reference", "Specify tags to add or remove, with no tag in both sets")

    card = api.graph.get(conn, "entity", entity_id, api, history=False)
    del card["created_at"], card["updated_at"]
    card["expected_updated_at"] = args.expected_updated_at
    card["tags"] = sorted((set(card["tags"]) | add) - remove)
    result = api.graph.put(conn, card, "entity", api)
    updated_at = conn.execute("SELECT updated_at FROM entities WHERE id=?", (entity_id,)).fetchone()[0]
    receipt = dict(status=result["status"], artifact_id=args.id, tags=card["tags"], updated_at=updated_at)
    if len(output.rendered(receipt)) > args.max_chars:
        receipt.update(tags=[], tags_truncated=True, read_more={"args": ["entity", "get", entity_id]})
    return catalog.bounded(receipt, args)
