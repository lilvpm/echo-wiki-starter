"""Local app-server fixture. No native agent, provider, credentials or network."""
import json
import os
from pathlib import Path
import sys
import time

if "--version" in sys.argv:
    print("codex-cli 0.177.4")
    sys.exit()

root = Path.cwd().parent
mode = (root / "scenario").read_text()
thread = "thread-544"
turn = "turn-544"
model = "gpt-6.3-astra"


def send(**event):
    print(json.dumps(event), flush=True)


def receive(method=None):
    event = json.loads(input())
    with (root / "requests").open("a") as f:
        print(json.dumps(event), file=f)
    if method:
        assert event["method"] == method, event
    return event


def respond(request, **result):
    send(id=request["id"], result=result)


def item(value, method="item/completed", tid=turn):
    send(method=method, params=dict(threadId=thread, turnId=tid, item=value))


def notify(status):
    send(method="turn/started" if status == "inProgress" else "turn/completed",
         params=dict(threadId=thread, turn=dict(id=turn, status=status, items=[])))


assert sys.argv[1:3] == ["app-server", "--stdio"]
for flag in ('model="gpt-6.3-astra"', 'model_reasoning_effort="high"', 'sandbox_mode="danger-full-access"',
             'features.multi_agent_v2=false', 'agents.enabled=false'):
    assert flag in sys.argv
assert os.environ["ECHO_TASK_ID"]
assert os.environ["PATH"].split(os.pathsep)[0] == os.environ["ECHO_GUARD_BIN"]
assert json.loads(os.environ["ECHO_GUARD_POLICY"])["unlocked"] == (["server"] if mode == "approved-quota" else [])
assert "OPENAI_API_KEY" not in os.environ
respond(receive("initialize"), userAgent="fixture")
receive("initialized")
req = receive("thread/resume" if mode == "resume" else "thread/start")
params = req["params"]
assert params["model"] == model and params["config"]["model_reasoning_effort"] == "high"
assert params["cwd"] == os.getcwd() and params["sandbox"] == "danger-full-access"
if mode == "resume":
    assert params["threadId"] == thread
else:
    assert params["allowProviderModelFallback"] is False
respond(req, thread={"id": thread}, model="wrong" if mode == "wrong" else model,
        reasoningEffort="low" if mode == "wrong-effort" else "high",
        sandbox={"type": "readOnly" if mode == "wrong-sandbox" else "dangerFullAccess"},
        approvalPolicy="never", cwd=os.getcwd())
req = receive("turn/start")
assert req["params"]["effort"] == "high" and req["params"]["model"] == model
assert req["params"]["threadId"] == thread
rollout = root / "sessions/2026/12/14/rollout-test-thread-544.jsonl"
rollout.parent.mkdir(parents=True, exist_ok=True)
rollout.write_text(json.dumps(dict(type="turn_context", payload=dict(
    model=model, effort="high", sandbox_policy={"type": "danger-full-access"}))) + "\n")
notify("inProgress")
respond(req, turn=dict(id=turn, status="inProgress"))
if mode in ("quota", "quota-mismatch", "approved-quota"):
    parts = req["params"]["input"]
    if mode == "quota-mismatch":
        parts[0]["text"] += "!"
    item(dict(id="original", type="userMessage", content=parts))
    send(method="turn/completed", params=dict(threadId=thread, turn=dict(
        id=turn, status="failed", error={"message": "usage_limit_reached"}, items=[])))
    sys.exit(0)
if mode == "rerouted":
    send(method="model/rerouted", params=dict(threadId=thread, turnId=turn, toModel="wrong"))
    sys.exit()
send(id=123, method="item/commandExecution/requestApproval", params={})
assert receive() == {"id": 123, "result": {"decision": "decline"}}
send(id=124, method="item/permissions/requestApproval", params={})
assert receive()["result"]["permissions"] == {}
cmd = dict(id="cmd", type="commandExecution", command="echo evidence")
item(cmd, "item/started")
item(dict(cmd, aggregatedOutput="evidence", exitCode=0))
(root / "ready").write_text(str(os.getpid()))
items = []
for _ in range(2 if mode == "two" else 1):
    msg = receive("turn/steer")
    p = msg["params"]
    assert set(p) == {"input", "threadId", "expectedTurnId", "clientUserMessageId"}
    assert p["threadId"] == thread and p["expectedTurnId"] == turn
    if mode == "stale":
        send(id=msg["id"], error={"code": -32600, "message": "expected active turn id turn-544 but found other"})
        break
    if mode == "disconnect":
        sys.exit(1)
    receipt = dict(id="msg", type="userMessage", clientId=p["clientUserMessageId"], content=p["input"])
    if mode != "history":
        respond(msg, turnId=turn)
    if mode == "uncertain":
        item(receipt, tid="other")
        item(dict(receipt, clientId="someone-else"))
        item(dict(receipt, content=[dict(type="text", text=p["input"][0]["text"] + "!")]))
        break
    items.append(receipt)
    if mode != "history":
        item(receipt)
        item(receipt)
if mode == "restart":
    while not (root / "finish").exists():
        time.sleep(.02)
send(method="thread/tokenUsage/updated", params=dict(threadId=thread, turnId=turn,
                                                    tokenUsage={"total": {"outputTokens": 123}}))
report = dict(status="done", summary=" | ".join(x["content"][0]["text"] for x in items) or "finished")
item(dict(id="answer", type="agentMessage", phase="final_answer",
          text="```echo-report\n" + json.dumps(report) + "\n```"))
if mode == "partial":
    sys.exit(1)
notify("completed")
if mode in ("uncertain", "history"):
    req = receive("thread/turns/list")
    assert req["params"]["threadId"] == thread and req["params"]["itemsView"] == "full"
    respond(req, data=[dict(id=turn, items=items)])
