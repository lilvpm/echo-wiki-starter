#!/usr/bin/env python3
"""Stands in for `gh`, backed by a JSON file named in FAKE_GH_STATE."""
import json, os, sys
path = os.environ["FAKE_GH_STATE"]
st = json.load(open(path))
a = sys.argv[1:]
save = lambda: json.dump(st, open(path, "w"))
prs = st.setdefault("prs", {})
if a[:2] == ["pr", "view"]:
    pr = prs.get(a[2]) or next((p for p in prs.values() if p["headRefName"] == a[2]), None)
    if not pr:
        sys.exit("no pull requests found")
    print(json.dumps(pr))
elif a[:2] == ["pr", "merge"]:
    pr = prs[a[2]]
    if a[a.index("--match-head-commit") + 1] != pr["headRefOid"]:
        sys.exit("head moved")
    pr["state"] = "MERGED"
    st.setdefault("merged", []).append(int(a[2]))
    if "--subject" in a:
        st.setdefault("subjects", []).append(a[a.index("--subject") + 1])
    save()
elif a[:2] == ["pr", "create"]:          # runner.publish
    if st.get("fail_create"):
        sys.exit("GraphQL: something went wrong")
    opt = lambda f: a[a.index(f) + 1]
    n = str(100 + len(prs))
    prs[n] = {"number": int(n), "state": "OPEN", "headRefName": opt("--head"), "title": opt("--title"),
              "body": open(opt("--body-file")).read()}
    st.setdefault("created", []).append(n)
    save()
elif a[:2] == ["pr", "edit"]:            # runner.publish, later steps
    st.setdefault("edited", []).append({"pr": a[2], "body": open(a[a.index("--body-file") + 1]).read()})
    save()
elif a[:1] == ["api"] and "/commits/" in a[1]:   # runner.unverified_main_moves
    sha = a[1].rsplit("/", 1)[1]
    commit = st.get("commits", {}).get(sha, st.get("commit_default"))
    if commit is None:
        sys.exit("HTTP 404")
    print(json.dumps({"sha": sha, "commit": commit}))
else:
    sys.exit(f"unexpected gh call {a}")
