"""Batched PR evidence transport for repository selection, with full pagination."""
import hashlib
import json
import os
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from repo_selection.selection import GitHub, write_json

ACTOR = "__typename login ... on User { databaseId } ... on Bot { databaseId } ... on Organization { databaseId }"
REVIEW = "databaseId state body submittedAt authorAssociation url author { " + ACTOR + " } commit { oid }"
COMMENT = "databaseId createdAt body author { " + ACTOR + " }"
PAGE = "pageInfo { hasNextPage endCursor }"


def needs_rest_timeline(name):
    return "Project" in name or name in {"ConvertedNoteToIssueEvent", "ConvertedFromDraftEvent"}


def user(actor):
    if not actor:
        return None
    return {"id": actor.get("databaseId"), "login": actor.get("login"), "type": actor.get("__typename")}


class GraphQLGitHub(GitHub):
    def __init__(self, cache):
        super().__init__(cache)
        self.prs = {}
        self.connections = {}
        self.timeline_fragment = None

    def graphql(self, query, variables):
        body = json.dumps({"query": query, "variables": variables}, sort_keys=True).encode()
        cached = self.cache / ("graphql-" + hashlib.sha256(body).hexdigest() + ".json")
        if cached.exists():
            return json.loads(cached.read_text())
        token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
        if not token:
            raise ValueError("GraphQL collection requires GITHUB_TOKEN or GH_TOKEN")
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                   "User-Agent": "Repo-Atlas-Selection"}
        for attempt in range(8):
            try:
                with urlopen(Request("https://api.github.com/graphql", data=body, headers=headers), timeout=60) as response:
                    payload = json.load(response)
                break
            except HTTPError as exc:
                try:
                    message = json.load(exc).get("message", "")
                except (ValueError, AttributeError):
                    message = ""
                retryable = exc.code in {429, 500, 502, 503, 504} or (exc.code == 403 and
                    ("rate limit" in message.lower() or exc.headers.get("Retry-After")))
                if not retryable or attempt == 7:
                    raise ValueError(f"GitHub GraphQL HTTP {exc.code}: {message[:400]}; rerun to resume cached requests") from None
                delay = max(60, float(exc.headers.get("Retry-After", "60"))) if exc.code in {403, 429} else min(60, 2 ** (attempt + 1))
                print(f"GitHub transient HTTP {exc.code}; retrying in {delay:.0f}s", flush=True)
                time.sleep(delay)
            except (URLError, TimeoutError) as exc:
                if attempt == 7:
                    raise ValueError(f"GitHub GraphQL connection failed: {exc}") from None
                time.sleep(min(60, 2 ** (attempt + 1)))
        if payload.get("errors") or not isinstance(payload.get("data"), dict):
            errors = "; ".join(error.get("message", "unknown error") + " " + str(error.get("path", ""))
                               for error in payload.get("errors", []))
            raise ValueError("GitHub returned incomplete GraphQL evidence: " + errors)
        write_json(cached, payload["data"])
        return payload["data"]

    def timeline_fields(self):
        if self.timeline_fragment is not None:
            return self.timeline_fragment
        schema = self.graphql('{ __type(name:"PullRequestTimelineItems") { possibleTypes { name } } }', {})
        types = [item["name"] for item in schema["__type"]["possibleTypes"]]
        details = self.graphql("{ __schema { types { name fields { name } } } }", {})
        fields_by_type = {item["name"]: {field["name"] for field in item.get("fields") or []}
                          for item in details["__schema"]["types"]}
        fragments = []
        for name in types:
            fields = fields_by_type[name]
            # Project fields require read:project even for public repositories.
            # Detect these nodes by type and retrieve that PR's full REST timeline.
            if needs_rest_timeline(name):
                continue
            if "createdAt" in fields:
                selection = "createdAt"
                if "actor" in fields:
                    selection += " actor { " + ACTOR + " }"
                fragments.append(f"... on {name} {{ {selection} }}")
        self.timeline_fragment = "__typename " + " ".join(fragments)
        return self.timeline_fragment

    def all_nodes(self, owner, name, number, connection, fields, initial):
        result = list(initial["nodes"])
        page = initial["pageInfo"]
        cursors = set()
        while page["hasNextPage"]:
            cursor = page["endCursor"]
            if not cursor or cursor in cursors:
                raise ValueError("GraphQL pagination failed to advance")
            cursors.add(cursor)
            query = '''query($owner:String!,$name:String!,$number:Int!,$cursor:String) {
              repository(owner:$owner,name:$name) { pullRequest(number:$number) { CONNECTION(first:100,after:$cursor) {
                nodes { FIELDS } PAGE
              } } }
            }'''.replace("CONNECTION", connection).replace("FIELDS", fields).replace("PAGE", PAGE)
            data = self.graphql(query, {"owner": owner, "name": name, "number": number, "cursor": cursor})
            batch = data["repository"]["pullRequest"][connection]
            result.extend(batch["nodes"])
            page = batch["pageInfo"]
        if any(node is None for node in result):
            raise ValueError(f"Unavailable {connection} evidence on PR #{number}")
        return result

    def load_prs(self, repository):
        if repository in self.prs:
            return
        owner, name = repository.split("/")
        timeline = self.timeline_fields()
        query = '''query($owner:String!,$name:String!,$cursor:String) {
          repository(owner:$owner,name:$name) { pullRequests(first:20,after:$cursor,orderBy:{field:CREATED_AT,direction:ASC}) {
            nodes { databaseId number createdAt mergedAt author { ACTOR }
              reviews(first:100) { nodes { REVIEW } PAGE }
              comments(first:100) { nodes { COMMENT } PAGE }
              timelineItems(first:100) { nodes { TIMELINE } PAGE }
            } PAGE
          } }
        }'''.replace("ACTOR", ACTOR).replace("REVIEW", REVIEW).replace("COMMENT", COMMENT).replace("TIMELINE", timeline).replace("PAGE", PAGE)
        cursor, cursors, prs = None, set(), []
        while True:
            data = self.graphql(query, {"owner": owner, "name": name, "cursor": cursor})
            batch = data["repository"]["pullRequests"]
            for node in batch["nodes"]:
                number = node["number"]
                raw = {"id": node["databaseId"], "number": number, "created_at": node["createdAt"],
                       "merged_at": node["mergedAt"], "user": user(node["author"])}
                prs.append(raw)
                self.connections[f"/repos/{repository}/pulls/{number}"] = raw
                for connection, fields in (("reviews", REVIEW), ("comments", COMMENT), ("timelineItems", timeline)):
                    nodes = self.all_nodes(owner, name, number, connection, fields, node[connection])
                    if connection == "reviews":
                        mapped = [{"id": r["databaseId"], "state": r["state"], "body": r["body"],
                                   "submitted_at": r["submittedAt"], "author_association": r["authorAssociation"],
                                   "html_url": r["url"], "user": user(r["author"]),
                                   "commit_id": (r.get("commit") or {}).get("oid")} for r in nodes]
                        path = f"/repos/{repository}/pulls/{number}/reviews"
                    elif connection == "comments":
                        mapped = [{"id": c["databaseId"], "body": c["body"], "created_at": c["createdAt"],
                                   "user": user(c["author"])} for c in nodes]
                        path = f"/repos/{repository}/issues/{number}/comments"
                    else:
                        path = f"/repos/{repository}/issues/{number}/timeline"
                        if any(needs_rest_timeline(e["__typename"]) for e in nodes):
                            mapped = list(super().pages(path))
                        else:
                            mapped = [{"event": re.sub(r"(?<!^)(?=[A-Z])", "_", e["__typename"]).lower(),
                                       "created_at": e.get("createdAt"), "actor": user(e.get("actor")),
                                       "graphql_type": e["__typename"]} for e in nodes]
                    self.connections[path] = mapped
            page = batch["pageInfo"]
            if not page["hasNextPage"]:
                break
            cursor = page["endCursor"]
            if not cursor or cursor in cursors:
                raise ValueError("PR pagination failed to advance")
            cursors.add(cursor)
        self.prs[repository] = prs

    def get(self, path, **params):
        if path in self.connections:
            return self.connections[path]
        return super().get(path, **params)

    def pages(self, path, **params):
        match = re.fullmatch(r"/repos/([^/]+/[^/]+)/pulls", path)
        if match:
            self.load_prs(match[1])
            yield from self.prs[match[1]]
        elif path in self.connections:
            yield from self.connections[path]
        else:
            yield from super().pages(path, **params)
