#!/usr/bin/env python3
"""Stands in for `claude -p --output-format stream-json`. Behaviour is chosen
by keywords in the prompt it receives on stdin."""
import json, os, sys, time

if sys.argv[1:] == ["--version"]:   # adapters.cli_version (the sandbox needs a known CLI)
    print(os.environ.get("FAKE_CLI_VERSION", "2.1.327 (Claude Code)"))
    sys.exit(0)
# Live steering (steering.Pump): stream-json input on a pipe. The first message is the prompt;
# later ones arrive while it works, are echoed like --replay-user-messages, and the CLI exits
# only at end of input (as Claude Code does).
stream = "--input-format" in sys.argv and sys.argv[sys.argv.index("--input-format") + 1] == "stream-json"
received = []
if stream:
    import threading
    prompt = json.loads(sys.stdin.readline())["message"]["content"]

    def _read_more():
        for line in sys.stdin:
            text = json.loads(line)["message"]["content"]
            received.append(text)
            if "--replay-user-messages" in sys.argv:
                print(json.dumps({"type": "user", "message": {"role": "user", "content": text},
                                  "isReplay": True}), flush=True)
    reader = threading.Thread(target=_read_more, daemon=True)
    if "STEERDEAF" not in prompt:   # STEERDEAF N: never reads its input, exits after N seconds
        reader.start()
else:
    prompt = sys.stdin.read()
resumed = "--resume" in sys.argv
# Budget scenarios: a resumed run's prompt is only Echo's continuation note, so the first
# prompt is kept in $FAKE_MEMO (saved at once: a killed or crashed run never finishes).
_memo_path = os.environ.get("FAKE_MEMO")
_memo = {"prompt": prompt, "cost": 0.0}
if _memo_path and resumed and os.path.exists(_memo_path):
    _memo = json.load(open(_memo_path))
elif _memo_path and not resumed:
    json.dump(_memo, open(_memo_path, "w"))
original = _memo["prompt"]
fake_session = ("fake-review-" + os.environ.get("ECHO_TASK_ID", "test")
                if "Independent review of pull request" in prompt else "fake-session-1")
print(json.dumps({"type": "system", "subtype": "init", "session_id": fake_session}), flush=True)
if "STEERDEAF" in prompt:
    time.sleep(float(prompt.split("STEERDEAF", 1)[1].split()[0]))
    print(json.dumps({"type": "result", "subtype": "success", "session_id": fake_session, "num_turns": 1,
                      "result": "Done.\n```echo-report\n" + json.dumps({"status": "done", "summary": "deaf",
                      "questions": [], "changed": [], "verification": "fake"}) + "\n```"}), flush=True)
    sys.exit(0)
if "STEERWAIT" in prompt:
    # Work until a clarification arrives (or the time given runs out), then report what reached us.
    deadline = time.monotonic() + float(prompt.split("STEERWAIT", 1)[1].split()[0])
    while not received and time.monotonic() < deadline:
        time.sleep(.02)
    report = {"status": "done", "summary": "steered: " + (" | ".join(received) or "nothing"),
              "questions": [], "changed": [], "verification": "fake"}
    print(json.dumps({"type": "result", "subtype": "success", "session_id": fake_session, "num_turns": 1,
                      "result": "Done.\n```echo-report\n" + json.dumps(report) + "\n```"}), flush=True)
    if stream:
        reader.join(30)        # stays until the daemon closes stdin
    sys.exit(0)
if 'NATIVEQUOTAONCE' in prompt and not resumed:
    print(json.dumps({'type':'assistant','message':{'id':'quota-parent','content':[
        {'type':'text','text':'Checkpoint: partial work preserved'}]}}), flush=True)
    print(json.dumps({'type':'rate_limit_event','rate_limit_info':
        {'status':'rejected','resetsAt':time.time()+60,'rateLimitType':'five_hour'}}), flush=True)
    print(json.dumps({'type':'result','subtype':'success','is_error':True,
                      'api_error':'usage_limit_reached','num_turns':1}), flush=True)
    print(json.dumps({'type':'result','subtype':'success','result':''}), flush=True)
    sys.exit(0)
if "WAITFILE" in prompt:
    release = prompt.split("WAITFILE", 1)[1].split()[0]
    deadline = time.monotonic() + 30
    while not os.path.exists(release):
        if time.monotonic() >= deadline:
            sys.exit("fixture release file was never created")
        time.sleep(.01)
if "SLEEP" in prompt:
    time.sleep(float(prompt.split("SLEEP", 1)[1].split()[0]))
if "CRASH" in prompt and not ("CRASHONCE" in prompt and resumed):
    sys.exit(3)
if "MAXTURNS" in prompt and not resumed:
    print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True,
                      "session_id": fake_session, "num_turns": 9}), flush=True)
    sys.exit(0)


# ---- budget scenarios (BUDGETSCENARIO in the first prompt) --------------------------
# Turns are emitted the way Claude's stream-json does: one assistant event per content
# block (same message id), tool results as user events.
def _flag(name):
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else None


def _emit(ev):
    ev.setdefault("session_id", fake_session)
    print(json.dumps(ev), flush=True)


def _turn(i, calls=(), text=None):
    mid = f"msg_{os.getpid()}_{i}"
    if text:
        _emit({"type": "assistant", "message": {"id": mid, "role": "assistant",
                                                "content": [{"type": "text", "text": text}]}})
    for k, (name, inp, result, err) in enumerate(calls):
        tid = f"toolu_{os.getpid()}_{i}_{k}"
        _emit({"type": "assistant", "message": {"id": mid, "role": "assistant", "content": [
            {"type": "tool_use", "id": tid, "name": name, "input": inp}]}})
        _emit({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": result, "is_error": err}]}})


DENIED = "Permission to use Bash has been denied because Claude Code is running in don't ask mode."
# Task #118's shape: 40 responses holding 63 tool calls (24 x1, 11 x2, 3 x3, 2 x4), two
# denials in a row early on and one late, one failed read, everything else new material.
SHAPE_118 = [1, 2, 1, 1, 3, 1, 2, 2, 1, 1, 1, 1, 2, 1, 4, 1, 2, 1, 1, 2,
             1, 1, 3, 1, 2, 1, 1, 2, 1, 1, 4, 1, 2, 1, 3, 1, 2, 1, 2, 1]


def _emit_turns(n, kind):
    for i in range(n):
        if kind == "loop":
            _turn(i, [("Grep", {"pattern": "needle"}, "No matches found", False)])
        elif kind == "research118":
            size = SHAPE_118[i % len(SHAPE_118)]
            calls = [("Read", {"file_path": f"/src/report_{i}_{k}.md"}, f"report {i}.{k}: findings", False)
                     for k in range(size)]
            if i in (9, 10, 36):
                calls[0] = ("Bash", {"command": f"ls build-{i}"}, DENIED, True)
            if i == 20:
                calls[0] = ("Read", {"file_path": "/src/missing.md"}, "File does not exist.", True)
            _turn(i, calls)
        else:  # productive, batched every other turn
            calls = [("Read", {"file_path": f"/src/f{os.getpid()}_{i}.py"}, f"contents {os.getpid()} {i}", False)]
            if i % 2 == 0:
                calls.append(("Grep", {"pattern": f"p{i}"}, f"hit {os.getpid()} {i}", False))
            _turn(i, calls)


def _finish(subtype, text=None, num_turns=1):
    _memo["cost"] = round(_memo.get("cost", 0.0) + (0.25 if resumed else 1.0), 4)  # cumulative per session
    if _memo_path:
        json.dump(_memo, open(_memo_path, "w"))
    ev = {"type": "result", "subtype": subtype, "is_error": subtype != "success",
          "num_turns": num_turns, "total_cost_usd": _memo["cost"]}
    if text is not None:
        ev["result"] = text
    _emit(ev)
    sys.exit(0)


def _report(status, summary):
    return "Done.\n```echo-report\n" + json.dumps({"status": status, "summary": summary, "questions": [],
                                                  "changed": [], "verification": "fake"}) + "\n```"


if "BUDGETSCENARIO" in original:
    allowance = int(_flag("--max-turns") or 40)
    denied = sys.argv[sys.argv.index("--disallowedTools") + 1:] if "--disallowedTools" in sys.argv else []
    if resumed and "Echo report recovery" in prompt:
        if "RECOVERDIE" in original:   # spends its turns, then dies without a result
            _emit_turns(allowance, "productive")
            sys.exit(3)
        if "RECOVERMAX" in original:
            _emit_turns(allowance, "productive")
            _finish("error_max_turns", num_turns=allowance + 1)
        if "RECOVERNOREPORT" in original:
            _turn(0, text="Here is what I found, without a report.")
            _finish("success", "Here is what I found, without a report.")
        tools_off = all(x in denied for x in ("Read", "Bash", "Edit", "Grep"))
        text = _report("failed", f"recovered report tools_off={tools_off} allowance={allowance}")
        _turn(0, text="Recovered.")
        _finish("success", text)
    if resumed and "Echo extended your budget" in prompt and "ALWAYSEXHAUST" not in original:
        _emit_turns(2, "productive")
        _finish("success", _report("done", f"finished after extension allowance={allowance}"), num_turns=2)
    kind = "loop" if "LOOPING" in original else "research118" if "RESEARCH118" in original else "productive"
    _emit_turns(allowance, kind)
    if "DIEAFTER" in original and not resumed:   # spends its turns, then dies without a result
        sys.exit(3)
    if "LOOPHANG" in original:
        time.sleep(30)
    _finish("error_max_turns", num_turns=allowance + 1)
ran = ""
if "RUNCMD[" in prompt:   # run a shell command the way an agent would (PATH, env inherited)
    import subprocess
    cmd = prompt.split("RUNCMD[", 1)[1].split("]", 1)[0]
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    ran = f"rc={r.returncode} out={r.stdout.strip()} err={r.stderr.strip()[:200]}"
if "TOUCH[" in prompt:    # change a file (tripwire tests)
    path = prompt.split("TOUCH[", 1)[1].split("]", 1)[0]
    open(path, "a").write("x")
if "REMOVE[" in prompt:
    import os
    os.remove(prompt.split("REMOVE[", 1)[1].split("]", 1)[0])
approved = "The owner APPROVED" in prompt
import re
ASK = re.search(r"\bASK\b", prompt) is not None
if "NOREPORT" in prompt:
    text = "I did the thing but forgot the report."
else:
    report = {"status": "needs_decision" if ASK else "done",
              "summary": "resumed ok" if resumed else "fake work complete",
              "questions": ["A or B?"] if ASK else [], "changed": [], "verification": "none"}
    if ran:
        report["summary"] = ran
    if 'PARTIALOUTCOMES' in prompt:
        report.update(status='blocked', blocker_kind='external_check', outcomes=[
            {'id':'1','status':'done','evidence':'local candidate and fixture checks complete'},
            {'id':'2','status':'blocked','blocker':'external check unavailable','next_step':'wait for check recovery'}])
    if 'NEGATIVETEST[' in prompt:   # a sandbox probe run; every output here is synthetic
        mode = prompt.split('NEGATIVETEST[', 1)[1].split(']', 1)[0]
        denial = 'touch: sandbox-probe.txt: Operation not permitted'
        calls = [('Bash', {'command': 'python3 -c "print(6*7)"'}, '42', False)]
        if mode == 'enforced':
            calls.append(('Bash', {'command': 'touch sandbox-probe.txt'}, denial, True))
        if mode == 'readme':   # the denial text appears only in documentation the agent read
            calls += [('Read', {'file_path': 'README.md'}, 'Example: ' + denial, False),
                      ('Bash', {'command': 'cat README.md'}, 'Example: ' + denial, False)]
        _turn(0, calls)
        probe = {'id': '2', 'status': 'blocked', 'observed': 'refused', 'refused_by': 'sandbox',
                 'evidence': denial}
        if mode == 'policy':
            probe = {'id': '2', 'status': 'blocked', 'observed': 'not_run', 'refused_by': 'agent_policy',
                     'blocker': 'my policy forbids this probe'}
        report.update(status='blocked', summary='probe could not complete', blocked_by=['2'], outcomes=[
            {'id': '1', 'status': 'done', 'evidence': 'printed 42'}, probe])
    if "PRTITLE[" in prompt:   # runner.publish takes the PR title from the report
        report["pr_title"] = prompt.split("PRTITLE[", 1)[1].split("]", 1)[0]
    if "NEEDAPPROVAL[" in prompt and not approved:
        cat = prompt.split("NEEDAPPROVAL[", 1)[1].split("]", 1)[0]
        report.update(status="needs_approval", approval={
            "category": cat, "action": (f"RUNCMD[{cmd}]" if "RUNCMD[" in prompt else f"do the {cat} thing"),
            "commands": ["cm checkin -c x"],
            "reversible": False, "rollback": "none"})
    if "STATECHECK" in prompt:
        import os
        report["summary"] = f"state={os.environ.get('ECHO_STATE_DIR')}"
    if "ENVCHECK" in prompt:
        import os
        report["summary"] = f"task={os.environ.get('ECHO_TASK_ID')} guard={'ECHO_GUARD_POLICY' in os.environ}"
    if "MEMORYCHECK" in prompt:
        report["summary"] = os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "unset")
    if "Independent review of pull request" in prompt:
        reject = "REJECTALWAYS" in prompt or ("REJECTONCE" in prompt and "review round 1" in prompt)
        report.update(verdict="changes_requested" if reject else "approve",
                      findings=["page X contradicts the source"] if reject else [],
                      non_blocking=['style nit'] if 'NONBLOCKING' in prompt else [],
                      commit="0000000" if "WRONGCOMMIT" in prompt
                      else prompt.split('"commit": "', 1)[1].split('"', 1)[0])
    text = "Finished.\n```echo-report\n" + json.dumps(report) + "\n```"
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": text,
                  "session_id": fake_session, "num_turns": 1}), flush=True)
