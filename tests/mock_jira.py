"""Mock Jira Cloud for testing jira_export.py. Not a faithful Jira; it models the
paging styles, inline-truncated comments/worklogs, bulk changelog paging, attachments,
429 with Retry-After, a 503, and Basic auth."""
import base64, json, re, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

AUTH = "Basic " + base64.b64encode(b"me@example.com:tok").decode()
PORT = int(sys.argv[1])
lock = threading.Lock()
counter = {"n": 0, "429": 0}

def mk_issues(pkey, nums, pid):
    out = []
    for n in nums:
        iid = pid * 10000 + n
        nc, nw = (n % 7) * 9, (n % 5)          # some issues exceed the inline limits
        out.append({"id": str(iid), "key": f"{pkey}-{n}", "nc": nc, "nw": nw,
                    "att": [{"id": str(iid * 10 + k), "filename": f"file {k}/x?.txt",
                             "size": len(f"att-{iid}-{k}".encode()) * 50}
                            for k in range(n % 3)],
                    "watch": n % 4})
    return out

PROJECTS = {
    "ABC": mk_issues("ABC", [n for n in range(1, 236) if n % 47 != 0], 1),  # 230 issues
    "DEF": mk_issues("DEF", range(1, 13), 2),
}
BY_ID = {i["id"]: i for v in PROJECTS.values() for i in v}

def comment(i, k): return {"id": f"{i['id']}-c{k}", "body": {"type": "doc", "content": []}, "author": {"displayName": "U"}}
def worklog(i, k): return {"id": f"{i['id']}-w{k}", "timeSpentSeconds": 60}
def history(i, k): return {"id": f"{i['id']}{k}", "created": f"2024-01-0{k+1}T00:00:00.000+0000", "items": [{"field": "status"}]}

def issue_json(i):
    return {"id": i["id"], "key": i["key"], "fields": {
        "summary": f"Summary {i['key']}", "status": {"name": "Open"}, "issuetype": {"name": "Task"},
        "created": "2024-01-01T00:00:00.000+0000", "updated": "2024-02-01T00:00:00.000+0000",
        "labels": ["x"], "watches": {"watchCount": i["watch"]},
        "comment": {"comments": [comment(i, k) for k in range(min(i["nc"], 20))], "total": i["nc"], "maxResults": 20},
        "worklog": {"worklogs": [worklog(i, k) for k in range(min(i["nw"], 2))], "total": i["nw"], "maxResults": 2},
        "attachment": [{**a, "content": "x"} for a in i["att"]]}}

def paged(items, q, key="values"):
    s = int(q.get("startAt", ["0"])[0]); m = int(q.get("maxResults", ["50"])[0])
    page = items[s:s + m]
    return {key: page, "startAt": s, "maxResults": m, "total": len(items), "isLast": s + m >= len(items)}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, obj=None, raw=None, headers=None):
        body = raw if raw is not None else (json.dumps(obj).encode() if obj is not None else b"")
        self.send_response(code)
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def handle_any(self, method):
        if self.headers.get("Authorization") != AUTH:
            return self.send(401, {"errorMessages": ["auth"]})
        with lock:
            counter["n"] += 1; n = counter["n"]
        if n % 37 == 0:
            with lock: counter["429"] += 1
            return self.send(429, {"x": 1}, headers={"Retry-After": "1", "RateLimit-Reason": "jira-burst-based"})
        if n == 50:
            return self.send(503, {"x": 1})
        u = urlparse(self.path); p = u.path; q = parse_qs(u.query)
        body = {}
        if method == "POST":
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        A = "/rest/api/3"
        if p == A + "/myself": return self.send(200, {"displayName": "Mock", "accountType": "atlassian"})
        if p == A + "/serverInfo": return self.send(200, {"baseUrl": "mock"})
        if p == A + "/field": return self.send(200, [{"id": "summary", "custom": False},
            {"id": "customfield_1", "custom": True, "schema": {"custom": "com.atlassian:select"}}])
        if p == A + "/field/customfield_1/context": return self.send(200, paged([{"id": "c1"}], q))
        if p == A + "/field/customfield_1/context/c1/option": return self.send(200, paged([{"id": "o1", "value": "Red"}], q))
        if p == A + "/project/search":
            if q.get("status") == ["archived"]: return self.send(200, paged([], q))
            return self.send(200, paged([{"id": "1", "key": "ABC", "name": "Alpha"}, {"id": "2", "key": "DEF", "name": "Delta"}], q))
        if p == A + "/users/search":
            users = [{"accountId": f"u{k}"} for k in range(2500)]
            s = int(q["startAt"][0]); m = int(q["maxResults"][0])
            return self.send(200, users[s:s + min(m, 1000)])
        if p == A + "/group/bulk": return self.send(200, paged([{"name": "devs", "groupId": "g1"}], q))
        if p == A + "/group/member": return self.send(200, paged([{"accountId": "u1"}], q))
        if p == "/rest/agile/1.0/board": return self.send(200, paged([{"id": 1, "type": "scrum"}, {"id": 2, "type": "kanban"}], q))
        if re.fullmatch(r"/rest/agile/1.0/board/\d+/configuration", p): return self.send(200, {"ok": 1})
        if p == "/rest/agile/1.0/board/1/sprint": return self.send(200, paged([{"id": 9}], q))
        m = re.fullmatch(A + r"/project/(\w+)/role", p)
        if m: return self.send(200, {"Admins": f"http://127.0.0.1:{PORT}{A}/project/{m[1]}/role/7"})
        if re.fullmatch(A + r"/project/\w+/role/7", p): return self.send(200, {"name": "Admins", "actors": []})
        if re.fullmatch(A + r"/project/\w+/(components|versions|statuses)", p): return self.send(200, [])
        if p == A + "/search/approximate-count":
            k = re.search(r'project = "(\w+)"', body["jql"])[1]
            return self.send(200, {"count": len(PROJECTS[k])})
        if p == A + "/search/jql":
            jql = body["jql"]; k = re.search(r'project = "(\w+)"', jql)[1]
            items = PROJECTS[k]
            c = re.search(r'key > "\w+-(\d+)"', jql)
            if c:
                if int(c[1]) % 47 == 0:   # deleted issue: real Jira rejects unknown keys
                    return self.send(400, {"errorMessages": ["bad key"]})
                items = [i for i in items if int(i["key"].split("-")[1]) > int(c[1])]
            off = int(body.get("nextPageToken") or 0); size = min(body.get("maxResults", 50), 100)
            page = items[off:off + size]; nxt = off + size
            r = {"issues": [issue_json(i) for i in page], "isLast": nxt >= len(items)}
            if nxt < len(items): r["nextPageToken"] = str(nxt)
            return self.send(200, r)
        if p == A + "/changelog/bulkfetch":
            entries = [(iid, history(BY_ID[iid], k)) for iid in body["issueIdsOrKeys"] for k in range(3)]
            off = int(body.get("nextPageToken") or 0); size = 50
            chunk = entries[off:off + size]
            grouped = {}
            for iid, h in chunk: grouped.setdefault(iid, []).append(h)
            r = {"issueChangeLogs": [{"issueId": k, "changeHistories": v} for k, v in grouped.items()]}
            if off + size < len(entries): r["nextPageToken"] = str(off + size)
            return self.send(200, r)
        m = re.fullmatch(A + r"/issue/(\d+)/(comment|worklog|remotelink|watchers)", p)
        if m:
            i = BY_ID[m[1]]
            if m[2] == "comment": return self.send(200, paged([comment(i, k) for k in range(i["nc"])], q, "comments"))
            if m[2] == "worklog": return self.send(200, paged([worklog(i, k) for k in range(i["nw"])], q, "worklogs"))
            if m[2] == "remotelink": return self.send(200, [{"id": 1, "object": {"url": "https://x"}}])
            return self.send(200, {"watchCount": i["watch"], "watchers": [{"accountId": "u1"}]})
        m = re.fullmatch(A + r"/attachment/content/(\d+)", p)
        if m:
            aid = m[1]; iid = aid[:-1]; k = aid[-1]
            return self.send(200, raw=(f"att-{iid}-{k}".encode() * 50), headers={"Content-Type": "application/octet-stream"})
        return self.send(404, {"errorMessages": [f"no mock for {p}"]})

    def do_GET(self): self.handle_any("GET")
    def do_POST(self): self.handle_any("POST")

srv = ThreadingHTTPServer(("127.0.0.1", PORT), H)
print("mock on", PORT, flush=True)
srv.serve_forever()
