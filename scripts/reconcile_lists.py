"""Reconcile GitHub star lists with the declarative `lists.toml`.

Dry run by default: prints the plan (renames, deletes, creates, membership
changes) and exits. Pass `--apply` to run it against GitHub. Before applying,
a JSON snapshot of the current lists and their members is written so the old
state can be rebuilt by hand if needed.

Order of operations keeps the account under GitHub's 32-list cap at every
step: rename in place (ids and members survive), delete undeclared lists,
create new ones, then set each declared repo's lists.

`updateUserListsForItem` replaces the full set of lists a repo belongs to, so
membership is computed from the whole file, not per list. Starred repos that
the file never names are not touched (but lose any list that gets deleted).
Repos named in the file that are not starred are skipped with a warning,
because adding a repo to a list stars it.

Transient GitHub server errors are retried for reads, renames and membership
changes (all safe to repeat), not for creates or deletes. If a run still
stops partway, run it again: the plan is recomputed from GitHub's state.

`--export` prints the current GitHub lists in `lists.toml` format instead.

Auth: `GITHUB_TOKEN`, else `gh auth token`. The token must belong to the
account that owns the lists (GraphQL `viewer`).
"""
import argparse
import json
import os
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any

GITHUB_GRAPHQL = "https://api.github.com/graphql"
UA = "awesome-lists-reconciler"
MAX_LISTS = 32
MAX_NAME = 32
MAX_DESCRIPTION = 160


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def get_token() -> str:
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        return token
    try:
        out = subprocess.run(
            ["gh", "auth", "token"], capture_output=True, text=True, check=True
        )
    except (OSError, subprocess.CalledProcessError):
        sys.exit("error: set GITHUB_TOKEN or log in with `gh auth login`")
    return out.stdout.strip()


def is_transient(errors: list[dict[str, Any]]) -> bool:
    """GitHub's generic server-side failure, as opposed to a bad query or input."""
    return all(
        "something went wrong" in (e.get("message") or "").lower()
        or e.get("type") in ("INTERNAL", "SERVICE_UNAVAILABLE", "TIMEOUT")
        for e in errors
    )


def graphql(
    query: str, variables: dict[str, Any], token: str, retry: bool = True
) -> dict[str, Any]:
    """Run one GraphQL request.

    `retry=False` is for mutations that are not safe to repeat (create,
    delete): a server error there may still have applied the change.
    """
    body = json.dumps({"query": query, "variables": variables}).encode()
    for attempt in range(4):
        req = urllib.request.Request(
            GITHUB_GRAPHQL,
            data=body,
            headers={
                "Authorization": f"bearer {token}",
                "Content-Type": "application/json",
                "User-Agent": UA,
            },
        )
        try:
            with urllib.request.urlopen(req) as resp:
                payload = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            # Secondary rate limits come back as 403/429 with Retry-After.
            if e.code in (403, 429, 502, 503, 504) and retry and attempt < 3:
                wait = int(e.headers.get("Retry-After") or 30 * (attempt + 1))
                log(f"  HTTP {e.code}, waiting {wait}s before retrying")
                time.sleep(wait)
                continue
            raise
        if "errors" in payload:
            if retry and attempt < 3 and is_transient(payload["errors"]):
                wait = 15 * (attempt + 1)
                log(f"  GitHub server error, waiting {wait}s before retrying")
                time.sleep(wait)
                continue
            raise RuntimeError(f"GraphQL errors: {payload['errors']}")
        return payload["data"]
    raise RuntimeError("unreachable")


LISTS_QUERY = """
query($cursor: String) {
  viewer {
    login
    lists(first: 50, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { id name description slug }
    }
  }
}
"""

LIST_ITEMS_QUERY = """
query($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on UserList {
      items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { ... on Repository { id nameWithOwner } }
      }
    }
  }
}
"""

STARS_QUERY = """
query($cursor: String) {
  viewer {
    starredRepositories(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { id nameWithOwner }
    }
  }
}
"""

CREATE = """
mutation($name: String!, $description: String) {
  createUserList(input: {name: $name, description: $description, isPrivate: false}) {
    list { id name }
  }
}
"""

UPDATE = """
mutation($id: ID!, $name: String, $description: String) {
  updateUserList(input: {listId: $id, name: $name, description: $description}) {
    list { id name }
  }
}
"""

DELETE = """
mutation($id: ID!) {
  deleteUserList(input: {listId: $id}) { clientMutationId }
}
"""

SET_LISTS = """
mutation($item: ID!, $lists: [ID!]!) {
  updateUserListsForItem(input: {itemId: $item, listIds: $lists}) {
    lists { id }
  }
}
"""


def paginate(query: str, variables: dict[str, Any], token: str, path: list[str]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        data = graphql(query, {**variables, "cursor": cursor}, token)
        conn = data
        for key in path:
            conn = conn[key]
        out.extend(n for n in conn["nodes"] if n)
        if not conn["pageInfo"]["hasNextPage"]:
            return out
        cursor = conn["pageInfo"]["endCursor"]


def fetch_state(token: str) -> dict[str, Any]:
    log("fetching star lists...")
    login = graphql(LISTS_QUERY, {"cursor": None}, token)["viewer"]["login"]
    lists = paginate(LISTS_QUERY, {}, token, ["viewer", "lists"])
    for lst in lists:
        lst["items"] = [
            n for n in paginate(LIST_ITEMS_QUERY, {"id": lst["id"]}, token, ["node", "items"])
            if "nameWithOwner" in n
        ]
        log(f"  {lst['name']}: {len(lst['items'])}")
    log("fetching starred repos...")
    stars = paginate(STARS_QUERY, {}, token, ["viewer", "starredRepositories"])
    log(f"  {len(stars)} starred")
    return {"login": login, "lists": lists, "stars": stars}


def load_spec(path: str) -> list[dict[str, Any]]:
    with open(path, "rb") as f:
        spec = tomllib.load(f).get("list", [])
    errors: list[str] = []
    seen: set[str] = set()
    for entry in spec:
        name = entry.get("name", "")
        if not name:
            errors.append("a [[list]] has no name")
        if len(name) > MAX_NAME:
            errors.append(f"{name!r}: name longer than {MAX_NAME} characters")
        if len(entry.get("description", "")) > MAX_DESCRIPTION:
            errors.append(f"{name!r}: description longer than {MAX_DESCRIPTION} characters")
        if name.lower() in seen:
            errors.append(f"{name!r}: declared twice")
        seen.add(name.lower())
        repos = entry.get("repos", [])
        if len(repos) != len({r.lower() for r in repos}):
            errors.append(f"{name!r}: a repo is listed twice")
    if len(spec) > MAX_LISTS:
        errors.append(f"{len(spec)} lists declared; GitHub allows {MAX_LISTS}")
    if errors:
        sys.exit("error: invalid lists file:\n  " + "\n  ".join(errors))
    return spec


def plan(spec: list[dict[str, Any]], state: dict[str, Any]) -> dict[str, Any]:
    by_name = {lst["name"].lower(): lst for lst in state["lists"]}
    claimed: set[str] = set()
    renames, updates, creates = [], [], []
    resolved: dict[str, str | None] = {}  # declared name -> existing list id
    for entry in spec:
        name, desc = entry["name"], entry.get("description", "")
        current = by_name.get(name.lower())
        if current is None and entry.get("was"):
            current = by_name.get(entry["was"].lower())
        if current is not None and current["id"] in claimed:
            current = None
        if current is None:
            creates.append(entry)
            resolved[name] = None
            continue
        claimed.add(current["id"])
        resolved[name] = current["id"]
        if current["name"] != name:
            renames.append((current, entry))
        elif (current["description"] or "") != desc:
            updates.append((current, entry))
    deletes = [lst for lst in state["lists"] if lst["id"] not in claimed]
    final_count = len(state["lists"]) - len(deletes) + len(creates)
    if final_count > MAX_LISTS:
        sys.exit(f"error: plan ends with {final_count} lists; GitHub allows {MAX_LISTS}")

    star_ids = {s["nameWithOwner"].lower(): s["id"] for s in state["stars"]}
    deleted_ids = {lst["id"] for lst in deletes}
    current_sets: dict[str, set[str]] = {}
    for lst in state["lists"]:
        if lst["id"] in deleted_ids:
            continue
        for it in lst["items"]:
            current_sets.setdefault(it["nameWithOwner"].lower(), set()).add(lst["id"])

    desired: dict[str, list[str]] = {}
    not_starred: list[str] = []
    for entry in spec:
        for repo in entry.get("repos", []):
            key = repo.lower()
            if key not in star_ids:
                not_starred.append(repo)
                continue
            desired.setdefault(key, []).append(entry["name"])

    moves = []
    for key, names in desired.items():
        have = current_sets.get(key, set())
        known = {resolved[n] for n in names if resolved[n]}
        if have == known and all(resolved[n] for n in names):
            continue
        moves.append({"repo": key, "item": star_ids[key], "lists": names})

    declared = set(desired)
    untouched = [s["nameWithOwner"] for s in state["stars"] if s["nameWithOwner"].lower() not in declared]
    return {
        "renames": renames,
        "updates": updates,
        "deletes": deletes,
        "creates": creates,
        "moves": moves,
        "resolved": resolved,
        "not_starred": sorted(set(not_starred)),
        "untouched": sorted(untouched, key=str.lower),
        "final_count": final_count,
    }


def print_plan(p: dict[str, Any], current_count: int) -> None:
    print(f"lists: {current_count} now -> {p['final_count']} after (cap {MAX_LISTS})")
    for cur, entry in p["renames"]:
        print(f"  rename  {cur['name']!r} -> {entry['name']!r}")
    for cur, _ in p["updates"]:
        print(f"  describe {cur['name']!r}")
    for lst in p["deletes"]:
        print(f"  delete  {lst['name']!r} ({len(lst['items'])} repos)")
    for entry in p["creates"]:
        print(f"  create  {entry['name']!r}")
    print(f"repos whose lists change: {len(p['moves'])}")
    for m in p["moves"]:
        print(f"  {m['repo']} -> {', '.join(m['lists'])}")
    if p["not_starred"]:
        print(f"skipped, not starred ({len(p['not_starred'])}): {', '.join(p['not_starred'])}")
    if p["untouched"]:
        print(f"starred but not in the file, left alone ({len(p['untouched'])}): {', '.join(p['untouched'])}")


def apply(p: dict[str, Any], token: str, delay: float) -> None:
    def run(query: str, variables: dict[str, Any], retry: bool = True) -> dict[str, Any]:
        data = graphql(query, variables, token, retry)
        time.sleep(delay)
        return data

    for cur, entry in p["renames"] + p["updates"]:
        log(f"updating {cur['name']!r} -> {entry['name']!r}")
        run(UPDATE, {"id": cur["id"], "name": entry["name"], "description": entry.get("description", "")})
    for lst in p["deletes"]:
        log(f"deleting {lst['name']!r}")
        run(DELETE, {"id": lst["id"]}, retry=False)
    for entry in p["creates"]:
        log(f"creating {entry['name']!r}")
        data = run(CREATE, {"name": entry["name"], "description": entry.get("description", "")}, retry=False)
        p["resolved"][entry["name"]] = data["createUserList"]["list"]["id"]
    total = len(p["moves"])
    for i, m in enumerate(p["moves"], 1):
        ids = [p["resolved"][n] for n in m["lists"]]
        log(f"[{i}/{total}] {m['repo']}")
        run(SET_LISTS, {"item": m["item"], "lists": ids})


def toml_str(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)


def export(state: dict[str, Any]) -> None:
    lines: list[str] = []
    for lst in state["lists"]:
        lines += ["[[list]]", f"name = {toml_str(lst['name'])}"]
        lines.append(f"description = {toml_str(lst['description'] or '')}")
        lines.append("repos = [")
        for it in sorted(lst["items"], key=lambda x: x["nameWithOwner"].lower()):
            lines.append(f"    {toml_str(it['nameWithOwner'])},")
        lines += ["]", ""]
    print("\n".join(lines).rstrip())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--file", default=os.environ.get("LISTS_FILE", "lists.toml"))
    ap.add_argument("--apply", action="store_true", help="run the plan against GitHub")
    ap.add_argument("--export", action="store_true", help="print current lists as TOML")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between mutations")
    ap.add_argument("--snapshot", help="where to write the pre-apply snapshot")
    args = ap.parse_args()

    token = get_token()
    state = fetch_state(token)
    if args.export:
        export(state)
        return 0

    spec = load_spec(args.file)
    p = plan(spec, state)
    print_plan(p, len(state["lists"]))
    if not args.apply:
        print("dry run; pass --apply to make these changes")
        return 0

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    snapshot = args.snapshot or f"lists-snapshot-{stamp}.json"
    with open(snapshot, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    log(f"snapshot written to {snapshot}")
    apply(p, token, args.delay)
    log("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
