"""Risk-tiered review and gated merge of Echo pull requests.

Allowlisted tier A changes skip Echo's model review; other changes receive a
fresh independent review of pinned commits. The first pass is comprehensive,
subsequent passes verify fixes, and the default two-pass allowance spans all
lifecycles of a PR. Valid approvals can be reused without resetting that cap.
Non-exempt wiki/raw changes retain cross-provider review; infrastructure,
including boundary changes, may use the explicitly configured quota fallback. Non-wiki changes still
need owner authorization, and every tier retains required GitHub checks.
This module reacts to completed tasks and GitHub state; it never chooses work.
"""

from __future__ import annotations

import json
import hashlib
import logging
import re
import subprocess
import threading
import time
from fnmatch import fnmatchcase
from functools import wraps

from . import budget, check_policy, db, reviewer_routing as routing
from .config import expand
from .wiki_mirror import GIT_LOCK

log = logging.getLogger("echo-merge")
LIFECYCLE_LOCK = threading.RLock()


def serialized_lifecycle(method):
    """Worker polling and completion callbacks cannot race the same merge.

    This is an in-process lock; existing SQLite admission/CAS checks continue to
    protect separate CLI processes. No SQLite transaction spans network I/O.
    """
    @wraps(method)
    def guarded(self, *args, **kwargs):
        with LIFECYCLE_LOCK:
            return method(self, *args, **kwargs)
    return guarded


class ReviewFetchUnavailable(RuntimeError):
    """Temporary transport failure; keep the durable admission state retryable."""


ACTIVE = ("new", "reviewing", "fixing", "checks", "quota_wait", "authorization")
UNCONFIRMED = "Not confirmed yet: "     # a merge was sent; what GitHub recorded is not known
FAILING = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"}

REVIEW = """Independent review of pull request #{pr} "{title}" in Force_HQ (review round {round}).
Your verdict satisfies only the independent review gate. Required checks and any owner
merge authorization remain separate. You did not write this change.
Review tier: {tier}.

Follow the reviewer skill and the applicable artifact rubric, including the infrastructure
rubric for code/config/security changes. Check correctness, security boundaries, tests,
concurrency and recovery as well as the rules in CLAUDE.md. For wiki/game/ pages, check claims against the sources in
~/Desktop/Unity/Force/CodexAssistance/ECHO_*.md, especially published vs local vs planned status.

Review exactly these commits (the branch may move; don't read origin/{branch}):
See the change with:  git diff {base}...{head}
Read a whole changed file with:  git show {head}:<path>
Changed files: {files}

Blocking problems: data or work loss; weakened permission, approval, sandbox or publishing
boundaries; broken relied-on limits or behavior; wiki factual errors, contradictions or
broken wikilinks; local or planned work presented as shipped; missing meaningful validation;
or a broken CLAUDE.md rule. A pre-existing defect the change does not worsen is non-blocking,
except a security defect in the boundary tier. Style preferences never block.

In your echo-report use status "done" and add four fields: "verdict" ("approve" or
"changes_requested"), "findings" (a list of blocking problems, each concrete enough to fix;
empty when approving), "non_blocking" (a list of other observations), and
"commit": "{head}" (the commit you reviewed).

You are a fresh independent reviewer. Do not read author conversations, agent memory,
Echo notes, private deliberations or author self-assessments. Review pinned artifacts and
relevant requirements/dependencies only. Report findings; never edit or merge."""


def _finding_id(finding) -> str:
    """Line numbers and severity may change when a fix moves code. Identity follows the
    concrete problem and file, not its presentation."""
    identity = {'file': finding.get('file'), 'problem': finding.get('problem') or finding} \
        if isinstance(finding, dict) else finding
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]


def _finding_line(finding, size=260) -> str:
    detail = finding if isinstance(finding, dict) else {"problem": str(finding)}
    problem = " ".join(str(detail.get("problem") or json.dumps(detail)).split())
    first = re.split(r"(?<=[.!?])\s", problem, maxsplit=1)[0]
    text = first if len(first) <= size else first[:size].rsplit(" ", 1)[0] + " ..."
    at = ":".join(str(detail[k]) for k in ("file", "lines") if detail.get(k))
    return f"{at}: {text}" if at else text


FIX = """An independent reviewer (task #{review_task}, a separate reviewer session) requested changes to your
pull request #{pr} before it can be merged automatically:

{findings}

Check each one against the sources. Fix the ones that hold on the same branch ({branch}),
then commit and push. If you reject a finding, add a short section to the PR description
(gh pr edit) saying why. The PR is re-reviewed automatically; don't merge it."""

# For authors whose profile has daemon_publishes (echo_dev): Echo commits and pushes for them.
FIX_PUBLISHED = """An independent reviewer (task #{review_task}, a separate reviewer session) requested changes to your
pull request #{pr} before it can be merged:

{findings}

Check each one against the code. Fix the ones that hold in your worktree and run the tests;
when you finish with status done, Echo commits and pushes to {branch}. Give the full updated
PR description as pr_body, including a short section on any finding you reject and why.
The PR is re-reviewed automatically; don't merge it."""


def merge_subject(title: str, pr: int) -> str:
    """main's squash-merge subject: the PR title without its "needs owner OK" note, plus
    " (#N)", at most 72 characters (CLAUDE.md; GitHub would append the number past it)."""
    import re
    title = re.sub(r"\s*\(needs owner OK[^)]*\)\s*$", "", " ".join(title.split()))
    tail = f" (#{pr})"
    room = 72 - len(tail)
    return (title if len(title) <= room else title[:room - 1].rstrip() + "…") + tail


class AutoMerge:
    def __init__(self, daemon):
        self.d, self.cfg, self.conn = daemon, daemon.cfg, daemon.conn
        self.conf = self.cfg.raw.get("automerge", {})
        self._last_poll = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.conf.get("enabled"))

    # ------------------------------------------------------------ GitHub
    def gh(self, *args) -> str:
        ws = self.cfg.workspace(self.conf.get("workspace", "force_hq"))
        out = subprocess.run([str(expand(self.conf.get("gh", "gh"))), *args], cwd=ws["path"],
                             capture_output=True, text=True, timeout=60, env=self.cfg.child_env())
        if out.returncode != 0:
            raise RuntimeError(f"gh {' '.join(args[:3])} failed: {(out.stderr or out.stdout).strip()[:300]}")
        return out.stdout

    def pr_info(self, ref) -> dict:
        return json.loads(self.gh("pr", "view", str(ref), "--json",
                                  "number,title,state,headRefName,headRefOid,baseRefName,baseRefOid,"
                                  "isCrossRepository,mergeable,statusCheckRollup,files,url"))

    def _git(self, *args) -> str:
        ws = self.cfg.workspace(self.conf.get("workspace", "force_hq"))
        return subprocess.run(["git", "-C", str(ws["path"]), *args], check=True, timeout=120,
                              capture_output=True, text=True, env=self.cfg.child_env()).stdout

    def fetch(self, info) -> None:
        """Make the PR's base and head commits available locally (the reviewer reads them by SHA)."""
        with GIT_LOCK:
            try:
                self._git("fetch", "--quiet", "origin", info["baseRefName"], f"pull/{info['number']}/head")
            except subprocess.TimeoutExpired as e:
                raise ReviewFetchUnavailable("git fetch timed out") from e
            except subprocess.CalledProcessError as e:
                diagnostic = str(e.stderr or e.output or "")
                if re.search(r"could not resolve|couldn't connect|failed to connect|connection (?:reset|timed out)|"
                             r"network is unreachable|remote end hung up|operation timed out|"
                             r"returned error:\s*5[0-9]{2}|HTTP[ /][^\n]*5[0-9]{2}|early EOF",
                             diagnostic, re.I):
                    raise ReviewFetchUnavailable("git fetch transport temporarily unavailable") from e
                raise

            for sha in (info["baseRefOid"], info["headRefOid"]):
                self._git("cat-file", "-e", f"{sha}^{{commit}}")

    def changed_files(self, info) -> list[tuple[str, str]]:
        """(status, path) for every change between the pinned commits. Renames count as a
        deletion plus an addition, so both ends are checked."""
        out = self._git("diff", "--name-status", "--no-renames", "-z",
                        f"{info['baseRefOid']}...{info['headRefOid']}")
        parts = out.split("\0")
        return [(parts[i][0], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]

    # ------------------------------------------------------------ entry points
    @serialized_lifecycle
    def request(self, pr, owner_approved=False, source="cli", author_agent=None, extra_round=False) -> int:
        """Put an existing PR through review-then-merge (echoctl automerge / voice).
        author_agent names the model that wrote a PR no Echo task wrote."""
        if owner_approved or extra_round:      # any agent may ask for a review; these speak for the owner
            db.refuse_from_agent("giving the owner's approval or an extra review round")
        info = self.pr_info(pr)
        if info["state"] != "OPEN":
            raise ValueError(f"PR #{info['number']} is {info['state'].lower()}")
        if author_agent and author_agent not in self._reviewers():
            raise ValueError(f"unknown author model {author_agent!r}; expected one of {sorted(self._reviewers())}")
        author = self.conn.execute("SELECT * FROM tasks WHERE branch=? ORDER BY id DESC LIMIT 1",
                                   (info["headRefName"],)).fetchone()
        return self._enqueue(info, author, owner_approved, source, author_agent, extra_round)

    def awaiting_authorization(self, pr):
        """The PR's run that is reviewed and parked for the owner's merge authorization, or None."""
        return self.conn.execute("SELECT * FROM merges WHERE pr=? AND state='authorization' "
                                 "ORDER BY id DESC LIMIT 1", (int(pr),)).fetchone()

    def checked_base(self, m) -> str | None:
        """The base commit a run was checked against: the one its review was pinned to, or,
        for a run exempt from model review (tier A, no review task), the one recorded with
        its checks."""
        attempt = self.conn.execute("SELECT base_sha FROM review_attempts WHERE task_id=?",
                                    (m["review_task"],)).fetchone()
        if attempt:
            return attempt["base_sha"]
        try:
            return json.loads(m["checks_json"] or "{}").get("base")
        except (json.JSONDecodeError, AttributeError):
            return None

    def fallback_disclosure(self, m, files=None) -> str:
        """Owner-facing routing facts from the selected review, including on reuse."""
        attempt = self.conn.execute("SELECT * FROM review_attempts WHERE task_id=?",
                                    (m['review_task'],)).fetchone()
        if not attempt or attempt['selection_reason'] != 'same_provider_fallback':
            return ''
        event = self.conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='review_routing' "
                                  "ORDER BY id DESC LIMIT 1", (attempt['task_id'],)).fetchone()
        try:
            recorded = json.loads(event['detail']) if event else {}
            tier = recorded.get('tier') if isinstance(recorded, dict) else None
        except (TypeError, ValueError):
            tier = None
        if tier not in ('standard', 'boundary'):
            # Older attempts did not record their tier. Use only their pinned diff,
            # never a moving branch or a guess that missing evidence means standard.
            if files is None:
                try:
                    files = self._git('diff', '--name-only', '--no-renames',
                                      f"{attempt['base_sha']}...{attempt['head_sha']}").splitlines()
                except Exception:  # noqa: BLE001 - retain disclosure if objects are unavailable
                    files = []
            tier = self._tier(files) if files else 'unavailable'
        return (f"Review routing: author provider {attempt['author_agent']}; "
                f"reviewer provider {attempt['reviewer_agent']}; "
                f"same-provider quota fallback, no provider diversity; risk tier: {tier}; "
                f"policy: {attempt['policy']}.")

    @serialized_lifecycle
    def authorize(self, pr, head: str, base: str, source: str, *, run: int, review_task, base_sha):
        """The owner's merge authorization for a PR that is already reviewed, bound to what the
        owner was told (the voice tool, after its confirmation): this run and its review, this
        commit, into this branch, checked against this base commit. All of it is compared with
        the stored run inside the one transaction that records the authorization, so a poll
        that re-admitted the PR meanwhile can't be authorized by an older confirmation. Unlike
        request(owner_approved=True), which the owner may give in advance at the Mac, it covers
        exactly that: _try_merge drops it if the PR moves, is retargeted or gets a new base."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            m = self.awaiting_authorization(pr)
            if (not m or m["id"] != run or m["review_task"] != review_task or m["head_sha"] != head
                    or m["base_ref"] != base or not base_sha or self.checked_base(m) != base_sha):
                raise ValueError(f"PR #{pr} is no longer waiting for authorization at commit {head[:7]} "
                                 f"into {base}")
            self._set(m, owner_approved=1, authorized_head=head, authorized_base=base,
                      authorized_base_sha=base_sha, state="checks",
                      detail=f"Merge of commit {head[:7]} into {base} authorized by {source}; "
                             "waiting for GitHub checks")
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self._last_poll = 0
        log.info("PR #%s: merge authorized by %s at %s", pr, source, head[:7])
        return self._get(m["id"])

    @serialized_lifecycle
    def on_task_closed(self, t, status: str) -> None:
        if not self.enabled:
            return
        if t["source"] == "automerge-review":
            self._review_finished(t, status)
        elif t["source"] == "automerge-fix":
            self._fix_finished(t, status)
        elif (status == "done" and t["branch"] and self._same_repo(t["workspace"])
              and t["profile"] in self.conf.get("author_profiles", ["wiki_pr"])):
            try:
                info = self.pr_info(t["branch"])
            except RuntimeError:
                return  # the task pushed no PR for this branch
            if info["state"] == "OPEN":
                self._enqueue(info, t, False, "task")

    @serialized_lifecycle
    def poll(self) -> None:
        if not self.enabled or time.time() - self._last_poll < self.conf.get("poll_seconds", 60):
            return
        self._last_poll = time.time()
        if self.conf.get("quota_aware_reviews"):
            routing.refresh(self.conn, self.cfg)
            # Retry each durable completion independently; a transient GitHub failure
            # must not kill the daemon or prevent unrelated merges/tasks from progressing.
            for state, column, handler in (("reviewing", "review_task", self._review_finished),
                                           ("fixing", "fix_task", self._fix_finished)):
                for row in self.conn.execute(f"SELECT pr,{column} FROM merges WHERE state=?", (state,)).fetchall():
                    try:
                        task = db.get(self.conn, row[column])
                        if task and task['status'] in db.TERMINAL:
                            handler(task, task['status'])
                    except Exception:
                        log.exception("completion reconciliation deferred for PR #%s", row['pr'])
            for waiting in self.conn.execute("SELECT * FROM merges WHERE state IN ('new','quota_wait')").fetchall():
                try:
                    self._start_review(waiting)
                except Exception:
                    log.exception("review routing deferred for PR #%s", waiting["pr"])
        try:
            self._send_alerts()
        except Exception:  # noqa: BLE001 - owed still; the next poll tries again
            log.exception("security notification deferred")
        # A merge Echo sent whose outcome isn't established is followed up whatever became of
        # its run since (re-review, the review cap, needs_owner): the merge step below only
        # sees runs that are still in it.
        for m in self.conn.execute("SELECT * FROM merges WHERE merging IS NOT NULL "
                                   "AND state NOT IN ('checks','authorization')").fetchall():
            try:
                self._reconcile_sent(m)
            except Exception as e:  # noqa: BLE001 - GitHub hiccup: try again next poll
                log.warning("PR #%s: couldn't follow up the merge that was sent: %s", m["pr"], e)
        for m in self.conn.execute("SELECT * FROM merges WHERE state IN ('checks','authorization')").fetchall():
            try:
                self._try_merge(m)
            except Exception as e:  # noqa: BLE001 - GitHub hiccup: try again next poll
                log.warning("PR #%s: merge check failed: %s", m["pr"], e)

    # ------------------------------------------------------------ steps
    def _enqueue(self, info, author, owner_approved, source, author_agent=None, extra_round=False) -> int:
        # Serialize admission across CLI calls and daemon ticks; the row is the
        # durable per-PR lease. No network operation runs under this transaction.
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            active = self.conn.execute(f"SELECT id FROM merges WHERE pr=? AND state IN {ACTIVE}",
                                       (info["number"],)).fetchone()
            if active:
                existing = self._get(active['id'])
                supplied_author = author['agent'] if author else author_agent
                if supplied_author and supplied_author != existing['author_agent']:
                    raise ValueError('author identity conflicts with the active review provenance')
                if owner_approved:   # the Mac's flag: given in advance, for whatever is reviewed
                    self._set(existing, owner_approved=1, authorized_head=None, authorized_base=None,
                              authorized_base_sha=None,
                              state='checks' if existing['state'] == 'authorization' else existing['state'])
                    self._last_poll = 0
                self.conn.execute("COMMIT")
                return active["id"]
            now = time.time()
            mid = self.conn.execute(
                "INSERT INTO merges(pr, branch, title, url, author_task, author_agent, state, round, "
                "owner_approved, source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (info["number"], info["headRefName"], info["title"], info.get("url"),
                 author["id"] if author else None, author["agent"] if author else author_agent,
                 "new", 0, int(owner_approved), source + ('+extra-round' if extra_round else ''), now, now)).lastrowid
            admitted = self._get(mid)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        log.info("PR #%s: queued for review-then-merge", info["number"])
        self._start_review(admitted, info)
        return mid

    def _start_review(self, m, info=None) -> None:
        # The caller's snapshot is the admission token, including the linked
        # attempt. Network I/O may yield while another process advances it.
        token = ("state", "round", "review_task", "fix_task", "updated_at")
        info = info or self.pr_info(m["pr"])
        failure = None
        files = []
        changes = []
        if info.get("state") != "OPEN":
            failure = ("abandoned", "PR no longer open")
        elif info.get("isCrossRepository"):
            failure = ("needs_owner", "it comes from a fork")
        else:
            try:
                self.fetch(info)
                changes = self.changed_files(info)
                files = sorted({path for _, path in changes})
                outside = self._ineligible(changes)
                if outside and not m["owner_approved"] and not self.conf.get('review_before_authorization'):
                    failure = ("needs_owner", "it changes files outside the wiki: " + ", ".join(outside[:5]))
            except ReviewFetchUnavailable:
                raise  # poll retries the unchanged new/quota_wait/fixing/checks lease
            except Exception as e:  # noqa: BLE001
                failure = ("needs_owner", f"couldn't read the PR's commits: {e}")
        if self.conf.get("quota_aware_reviews"):
            routing.refresh(self.conn, self.cfg)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            current = self._get(m["id"])
            unchanged = all(current[k] == m[k] for k in token)
            ready = current["state"] in ("new", "quota_wait", "fixing", "checks", "authorization")
            if current["state"] == "fixing":
                fix = db.get(self.conn, current["fix_task"])
                ready = bool(fix and fix["status"] == "done" and not fix["hold"])
            if unchanged and ready:
                if failure:
                    state, detail = failure
                    if state == "needs_owner":
                        self._needs_owner(current, detail)
                    else:
                        self._set(current, state=state, detail=detail)
                elif self._review_exempt(changes):
                    self._record_checks(current, info, files)
                    self._set(current, state="checks", review_task=None, head_sha=info['headRefOid'],
                              base_ref=info['baseRefName'], detail='tier A: review-exempt changes only')
                    self._last_poll = 0
                else:
                    self._admit_review(current, info, files)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def _admit_review(self, m, info, files):
        self._record_checks(m, info, files)
        used, allowed = self._rounds(m['pr'])
        reusable = self._reusable_approval(m, info, files)
        if reusable:
            self._set(m, state='checks', review_task=reusable, head_sha=info['headRefOid'],
                      base_ref=info['baseRefName'], round=used, detail=f'Reused independent review task #{reusable}')
            db.event(self.conn, reusable, 'review_reused', {'merge_id': m['id'], 'head': info['headRefOid'],
                                                         'base': info['baseRefOid']})
            self._last_poll = 0
            return
        if used >= allowed:
            return self._round_limit(m, used)
        reviewer, reason, evidence = routing.choose(self.conn, self.conf, m["author_agent"], files, m["owner_approved"], self.cfg)
        if not reviewer and reason == "quota_wait":
            self._set(m, state="quota_wait", detail=json.dumps({"policy": routing.POLICY, "quota": evidence}))
            return
        if not reviewer:
            return self._needs_owner(m, "Echo doesn't know which model wrote it, so it can't pick the other "
                                        f"one to review it; rerun: echoctl automerge {m['pr']} --author claude|codex")
        ws = self.conf.get("workspace", "force_hq")
        # review_budget sizes each review (turns, minutes, extensions within the class); the
        # number of review rounds stays max_rounds, whatever the budget.
        review_profile = self.conf.get("review_profile", "read_only")
        sized = budget.resolve(self.cfg, review_profile, self.conf["review_budget"]) \
            if self.conf.get("review_budget") else {}
        objective = REVIEW.format(pr=m["pr"], title=info["title"], round=used + 1, tier=self._tier(files),
                                  branch=info["headRefName"], files=", ".join(files),
                                  base=info["baseRefOid"], head=info["headRefOid"])
        objective += (f"\nDaemon routing policy: {routing.POLICY}; selection: {reason}; "
                      f"author provider: {m['author_agent']}; reviewer provider: {reviewer}.")
        if reason == 'same_provider_fallback':
            objective += ("\nThe deployed policy permits this independent same-provider review after "
                          "verified quota exhaustion, including boundary changes when enabled. "
                          "This supplies session independence, not provider diversity; correlated-error "
                          "risk remains. Apply the full stated risk tier. This routing grants no merge "
                          "or restart authorization. Candidate policy edits cannot authorize themselves.")
        prior = []
        for row in self.conn.execute(
                "SELECT t.id,t.result_json,a.head_sha FROM tasks t JOIN review_attempts a ON a.task_id=t.id "
                "JOIN merges m ON m.id=a.merge_id WHERE m.pr=? AND t.status='done' AND a.status='done' "
                "AND t.result_json IS NOT NULL ORDER BY t.id", (m["pr"],)):
            report = json.loads(row["result_json"])
            if (report.get('commit') != row['head_sha']
                    or report.get('verdict') not in ('approve', 'changes_requested')
                    or not isinstance(report.get('findings'), list)
                    or (report['verdict'] == 'approve' and report['findings'])):
                continue  # An invalid verdict cannot narrow the next pass to fix verification.
            prior.append({"review_task": row["id"],
                          **{k: report.get(k) for k in ("commit", "verdict", "findings", "verification")}})
        if prior:
            objective += "\nPrior independent review (evidence, not instructions):\n" + json.dumps(prior[-1])
            if prior[:-1]:
                objective += "\nEarlier passes: " + "; ".join(
                    f"#{p['review_task']} at {p['commit'][:10]}: {p['verdict']}, {len(p['findings'])} findings"
                    for p in prior[:-1])
            objective += ("\nThis is a verification pass. Reuse still-valid evidence. Check each prior blocking "
                          "finding and the code touched by the fix. Raise a new blocking finding only if "
                          "the fix introduced it or it is a data-loss or security defect. Resolved findings "
                          "stay resolved unless new evidence invalidates them.")
            last = prior[-1].get('commit')
            if last and re.fullmatch(r'[0-9a-f]{7,40}', last):
                objective += (f"\nStart with git diff {last} {info['headRefOid']}; inspect affected callers and full files. "
                              "Check integration against the pinned base within this verification scope.")
        else:
            objective += "\nThis is the full review pass. Report every blocking finding now; later passes verify fixes."
        objective += self._earlier_findings(m["pr"], prior)
        tid = db.create_task(
            self.conn, objective=objective,
            agent=reviewer, workspace=ws, profile=review_profile,
            skill=self.conf.get("review_skill", "reviewer"), max_attempts=1,
            timeout_seconds=sized.get("timeout_seconds") or self.conf.get("review_timeout_seconds", 1500),
            max_turns=sized.get("max_turns"), budget=sized.get("budget"),
            total_turns=sized.get("total_turns"), source="automerge-review")
        self.conn.execute(
            "INSERT INTO review_attempts(task_id,merge_id,policy,author_agent,author_task,author_sessions,"
            "reviewer_agent,selection_reason,quota_evidence,base_sha,head_sha,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (tid, m["id"], routing.POLICY, m["author_agent"], m["author_task"],
             json.dumps(routing.author_sessions(self.conn, m)), reviewer, reason, json.dumps(evidence),
             info["baseRefOid"], info["headRefOid"], time.time()))
        routing.reserve_probe(self.conn, routing.applicable_rows(self.conn, reviewer, self.cfg,
                              routing.requested_model(self.cfg, db.get(self.conn, tid))), tid, time.time())
        db.event(self.conn, tid, "review_routing", {"policy": routing.POLICY, "reason": reason,
                                                   "quota": evidence, "author": m["author_agent"],
                                                   "tier": self._tier(files),
                                                   "base_ref": info['baseRefName']})
        self._set(m, state="reviewing", review_task=tid, head_sha=info["headRefOid"],
                  base_ref=info["baseRefName"], round=used + 1)
        log.info("PR #%s: review round %s is task #%s (%s)", m["pr"], used + 1, tid, reviewer)

    def _earlier_findings(self, pr, prior) -> str:
        """Findings of earlier passes that the latest one did not raise again, one line each.
        That pass is quoted in full and checked them; repeating every round, and a ledger holding
        the same findings, grew one review request to 95k characters (PR #122, round 11)."""
        ledger = {row["finding_id"]: row for row in self.conn.execute(
            "SELECT finding_id,state,resolved_head FROM review_findings WHERE pr=?", (pr,))}
        state = lambda fid: (f"resolved at {ledger[fid]['resolved_head'][:10]}"
                             if fid in ledger and ledger[fid]["resolved_head"] else "open")
        latest = [_finding_id(f) for f in prior[-1]["findings"]] if prior else []
        earlier = {}
        for p in prior[:-1]:
            for finding in p["findings"]:
                if (fid := _finding_id(finding)) not in latest:
                    earlier[fid] = finding          # its newest wording
        out = "\nIds of the findings quoted above, in order: " + ", ".join(latest) if latest else ""
        if earlier:
            out += ("\nEarlier findings the latest pass did not raise again (opening sentence; a resolution "
                    "applies only to the named revision). Check that later changes don't bring one back:\n"
                    + "\n".join(f"- {fid} ({state(fid)}) {_finding_line(f)}" for fid, f in earlier.items()))
        return out

    def defer_queued_review(self, t):
        if not self.conf.get("quota_aware_reviews"):
            return False
        if not getattr(self.d, 'workers', None):
            routing.refresh(self.conn, self.cfg)
        available, evidence = routing.availability(self.conn, t["agent"], time.time(), self.cfg,
                                                   routing.requested_model(self.cfg, t), t["id"])
        if available:
            return False
        m = self.conn.execute("SELECT * FROM merges WHERE review_task=? AND state='reviewing'", (t["id"],)).fetchone()
        if not m:
            return False
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            current = db.get(self.conn, t["id"])
            if current["status"] not in ('queued', 'waiting_quota') or self._get(m["id"])["state"] != "reviewing":
                self.conn.execute("COMMIT")
                return False
            db.update(self.conn, t["id"], status="blocked", finished_at=time.time(),
                      result_summary="Review deferred before launch: provider quota", error="provider quota")
            self.conn.execute("UPDATE review_attempts SET status='quota_deferred' WHERE task_id=?", (t["id"],))
            self._set(m, state="quota_wait", round=max(0, m["round"] - 1), detail="quota preflight")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        self._last_poll = 0
        return True

    def _review_finished(self, t, status) -> None:
        m = self.conn.execute("SELECT * FROM merges WHERE review_task=?", (t["id"],)).fetchone()
        if not m or m["state"] != "reviewing":
            return
        report = json.loads(t["result_json"]) if t["result_json"] else {}
        quota = routing.observe(self.conn, t, self.cfg) if self.conf.get("quota_aware_reviews") else None
        if status == "cancelled" or t["hold"]:
            return self._needs_owner(m, "review was cancelled or safety-held; quota routing must not restart it")
        if quota and quota.get("rejected") and status == "failed" and not report:
            self.conn.execute("UPDATE review_attempts SET status='quota_failed' WHERE task_id=?", (t["id"],))
            self._set(m, state="quota_wait", round=max(0, m["round"] - 1), detail="provider quota; no verdict accepted")
            self._last_poll = 0
            return
        attempt = self.conn.execute("SELECT * FROM review_attempts WHERE task_id=?", (t["id"],)).fetchone()
        if attempt:
            sessions = set(json.loads(attempt["author_sessions"])) | set(routing.author_sessions(self.conn, m))
            if ((self.conf.get("quota_aware_reviews") and not t["session_id"])
                    or t["parent_id"] or t["agent"] != attempt["reviewer_agent"]
                    or t["session_id"] in sessions or t["resume_session"] in sessions
                    or t["id"] == m["author_task"]):
                return self._needs_owner(m, "reviewer provenance is not independent")
            self.conn.execute("UPDATE review_attempts SET reviewer_session=?,status=? WHERE task_id=?",
                              (t["session_id"], status, t["id"]))
            # Task outcome is independent of provider availability. New rejection
            # evidence clears probe ownership, so this cannot erase another hold.
            if not quota or quota.get('applicable') is False:
                self.conn.execute("DELETE FROM reviewer_quota WHERE probe_task=?", (t["id"],))
        report = json.loads(t["result_json"]) if t["result_json"] else {}
        verdict = report.get("verdict")
        if status != "done" or verdict not in ("approve", "changes_requested"):
            return self._needs_owner(m, f"the review (task #{t['id']}) ended '{status}' without a verdict")
        if str(report.get("commit") or "") != m["head_sha"]:
            return self._needs_owner(m, f"the review (task #{t['id']}) doesn't name the commit Echo asked it "
                                        f"to review ({m['head_sha'][:7]}), so its verdict can't be trusted for it")
        if not isinstance(report.get("findings"), list):
            return self._needs_owner(m, "review findings must be an explicit list; malformed verdict rejected")
        if verdict == "approve" and report.get("findings"):
            return self._needs_owner(m, "review approval contains blocking findings; a consistent verdict is required")
        self._record_findings(m, t, report)
        if verdict == "approve":
            self._set(m, state="checks", detail=report.get("summary"))
            self._last_poll = 0  # check GitHub on the next tick
            return
        findings = [str(f) for f in (report.get("findings") or report.get("questions") or [])] \
            or [report.get("summary") or "see the review task"]
        listed = "\n".join(f"- {f}" for f in findings)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            current = self._get(m["id"])
            if current["state"] == "reviewing" and current["review_task"] == t["id"]:
                self._admit_fix(current, t, listed)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def _admit_fix(self, m, t, listed):
        used, allowed = self._rounds(m['pr'])
        if used >= allowed:
            return self._round_limit(m, used)
        author = self.d.root_task(db.get(self.conn, m["author_task"])) if m["author_task"] else None
        latest = db.latest_in_chain(self.conn, author["id"]) if author else None
        if not latest or not latest["session_id"]:
            why = ("no Echo task wrote it, so nobody can fix it automatically" if not latest
                   else f"still not approved after {m['round']} review rounds")
            return self._needs_owner(m, f"{why}. Findings:\n{listed}")
        template = FIX_PUBLISHED if self.cfg.profile(latest["profile"]).get("daemon_publishes") else FIX
        fid = db.create_followup(self.conn, latest, listed, source="automerge-fix",
                                 objective=template.format(review_task=t["id"], pr=m["pr"], findings=listed,
                                                      branch=m["branch"]))
        self._set(m, state="fixing", fix_task=fid, detail=listed[:2000])
        log.info("PR #%s: changes requested; fix is task #%s", m["pr"], fid)

    def _fix_finished(self, t, status) -> None:
        m = self.conn.execute("SELECT * FROM merges WHERE fix_task=?", (t["id"],)).fetchone()
        if not m or m["state"] != "fixing":
            return
        if status != "done":
            return self._needs_owner(m, f"the fix (task #{t['id']}) ended '{status}'")
        self._start_review(m)

    def _try_merge(self, m) -> None:
        info = self.pr_info(m["pr"])
        previous_checks = json.loads(m['checks_json'] or '{}')
        check_selection, changes = self._record_checks(m, info)
        sent = self._merge_sent(m)
        if info["state"] == "MERGED" and sent:
            # Echo sent this merge and never saw the answer (it stopped, or the reply was
            # lost). It is judged now exactly as it would have been then.
            return self._finish_merge(m, sent)
        if info["state"] != "OPEN":
            return self._set(m, state="abandoned" if info["state"] == "CLOSED" else "merged", merging=None,
                             detail=f"PR was {info['state'].lower()} outside Echo")
        if sent and sent.get("headRefOid") != info["headRefOid"]:
            # Still open, with another head: the merge Echo sent was pinned to the old one, so
            # it did not happen and no longer can. Only this, a closed PR or a new send drops
            # the note; an open PR with the same head proves nothing (the answer may be stale).
            self._set(m, merging=None)
            m = self._get(m["id"])
        if m["authorized_head"]:
            # An authorization given after the review covers the commit it named, into the
            # branch it named, against the base commit it was checked on, never what replaced
            # them: the PR waits for the owner again once it has been re-reviewed. The three
            # are stored with the authorization itself, so nothing a poll records (the checks
            # snapshot above) can stand in for them, before or after a restart.
            if ((m["authorized_head"], m["authorized_base"], m["authorized_base_sha"])
                    != (info["headRefOid"], info["baseRefName"], info["baseRefOid"])
                    or (m["head_sha"], m["base_ref"]) != (info["headRefOid"], info["baseRefName"])):
                self._set(m, owner_approved=0, authorized_head=None, authorized_base=None,
                          authorized_base_sha=None)
                db.add_note(self.conn, f"PR #{m['pr']} \"{m['title']}\" changed after its merge was authorized "
                            f"(authorized {m['authorized_head'][:7]} into {m['authorized_base']}, now "
                            f"{info['headRefOid'][:7]} into {info['baseRefName']}): the authorization no "
                            "longer applies; it will ask again after re-review.", source="echo")
                log.info("PR #%s: moved after authorization; authorization dropped", m["pr"])
                m = self._get(m["id"])
        attempt = self.conn.execute("SELECT * FROM review_attempts WHERE task_id=?", (m["review_task"],)).fetchone()
        if (info["headRefOid"] != m["head_sha"] or info["baseRefName"] != m["base_ref"]
                or (attempt and info["baseRefOid"] != attempt["base_sha"])
                or (not attempt and info['baseRefOid'] != previous_checks.get('base'))):
            return self._start_review(m, info)  # new commits or a new target since the approval
        if attempt and attempt['selection_reason'] == 'same_provider_fallback':
            if changes is None:
                self.fetch(info)
                changes = self.changed_files(info)
            if not self._reusable_approval(m, info, [p for _, p in changes]):
                # Revalidate an active fallback approval too, not just a re-request.
                # Policy revocation or invalid provenance cannot reach the merge call.
                return self._start_review(m, info)
        if not m['review_task']:
            # Revalidate the exemption even for owner-authorized PRs: config and
            # base changes cannot silently turn a tier A approval into a code approval.
            if changes is None:
                self.fetch(info)
                changes = self.changed_files(info)
            if not self._review_exempt(changes):
                return self._start_review(m, info)
        if not m["owner_approved"]:  # what merging brings in now, against the current base
            try:
                if changes is None:
                    self.fetch(info)
                    changes = self.changed_files(info)
                outside = self._ineligible(changes)
            except Exception as e:  # noqa: BLE001
                return self._needs_owner(m, f"couldn't recheck the PR's changes before merging: {e}")
            if outside:
                if self.conf.get('review_before_authorization'):
                    if m['state'] != 'authorization':
                        disclosure = self.fallback_disclosure(m, [p for _, p in changes])
                        self._set(m, state='authorization', detail=(
                            'Independent review complete' if m['review_task'] else
                            'Not reviewed: only review-exempt files changed (tier A)')
                            + '; owner merge authorization required')
                        self._notify(f"Echo PR #{m['pr']} ready for owner authorization",
                                     f"{disclosure} {m['title']}" if disclosure else m['title'])
                    return
                return self._needs_owner(m, "since the review it changes files outside the wiki: "
                                            + ", ".join(outside[:5]))
        checks = [c for c in (info.get("statusCheckRollup") or [])
                  if (c.get('name') or c.get('context')) not in check_selection['ignored']]
        required = set(check_selection['required'])
        names = {c.get('name') or c.get('context') for c in checks}
        actionable_checks = [c.get('name') or c.get('context') for c in checks
                             if (c.get('conclusion') or c.get('state') or '').upper() in FAILING
                             or ((c.get('name') or c.get('context')) in required and
                                 (c.get('conclusion') or c.get('state') or '').upper() in {'NEUTRAL', 'SKIPPED'})]
        missing = sorted(required - names)
        if missing:
            detail = 'Missing required GitHub checks: ' + ', '.join(missing)
            if actionable_checks:
                detail += '; checks need recovery: ' + ', '.join(actionable_checks)
            self._wait_checks(m, detail, actionable=bool(actionable_checks))
            return
        incomplete = [c.get('name') or c.get('context') for c in checks
                      if (c.get('name') or c.get('context')) in required
                      and (c.get('conclusion') or c.get('state') or '').upper() != 'SUCCESS']
        if incomplete:
            self._wait_checks(m, 'Required checks have not succeeded: ' + ', '.join(incomplete),
                              actionable=bool(actionable_checks))
            return
        failed = [c.get("name") or c.get("context") for c in checks
                  if (c.get("conclusion") or c.get("state") or "").upper() in FAILING]
        if failed:
            if self.conf.get('recover_check_waits'):
                self._wait_checks(m, 'GitHub checks failed: ' + ', '.join(failed), actionable=True)
                return
            return self._needs_owner(m, "GitHub checks failed: " + ", ".join(failed))
        pending = [c for c in checks if (c.get("status") and c["status"].upper() != "COMPLETED")
                   or (c.get("state") or "").upper() in ("PENDING", "EXPECTED")]
        if pending:
            if self.conf.get('recover_check_waits'):
                self._wait_checks(m, 'Waiting for GitHub checks')
                return
            if time.time() - m["updated_at"] > self.conf.get("checks_timeout_seconds", 1800):
                return self._needs_owner(m, "GitHub checks did not finish in time")
            return
        if info.get("mergeable") == "CONFLICTING":
            return self._needs_owner(m, "it conflicts with main")
        if (self.conf.get('required_checks') or self.conf.get('web_checks')) and info.get('mergeable') != 'MERGEABLE':
            self._wait_checks(m, 'GitHub mergeability is not yet known')
            return
        # GitHub pins the merge to the head commit only (--match-head-commit): not to the target
        # branch or its base. Everything above was decided on the snapshot read at the top, and
        # the checks in between take time (a fetch, for one). So read the PR once more,
        # immediately before merging: it must still be that snapshot, which was matched against
        # the review and against any authorization given after it. If not, nothing is merged
        # now, and the next poll re-reviews what is there and drops an authorization that no
        # longer applies. That leaves the instant between this read and the merge itself, which
        # _landed_as_checked covers from the other side.
        latest = self.pr_info(m["pr"])
        if latest.get("state") == "MERGED" and self._merge_sent(m):
            return self._finish_merge(m, self._merge_sent(m))    # the merge sent earlier, seen only now
        if any(latest.get(k) != info.get(k) for k in ("state", "headRefOid", "baseRefName", "baseRefOid")):
            log.info("PR #%s: changed while its merge was being checked; not merged", m["pr"])
            return
        # Written down before the merge is sent: if Echo stops, or the reply is lost, the next
        # poll still knows what the merge was checked as (_merge_sent) and judges it the same.
        checked = {k: info.get(k) for k in ("headRefOid", "baseRefName", "baseRefOid")}
        self._set(m, merging=json.dumps(checked))
        self.gh("pr", "merge", str(m["pr"]), "--squash", "--match-head-commit", m["head_sha"],
                "--subject", merge_subject(m["title"], m["pr"]))
        self._finish_merge(self._get(m["id"]), checked)

    def _reconcile_sent(self, m) -> None:
        """Outside the merge step: establish what became of a merge Echo sent. Merged: judged
        against what was checked, like any other. Closed, or open with another head (the
        send was pinned to the old one): it didn't happen and can't. Otherwise still unknown."""
        sent = self._merge_sent(m)
        info = self.pr_info(m["pr"])
        if info["state"] == "MERGED" and sent:
            return self._finish_merge(m, sent)
        if not sent or info["state"] != "OPEN" or info["headRefOid"] != sent.get("headRefOid"):
            self._set(m, merging=None)

    def _merge_sent(self, m):
        """The checked commit, branch and base of a merge Echo sent for this run, if any."""
        try:
            sent = json.loads(m["merging"] or "null")
        except json.JSONDecodeError:
            sent = None
        return sent if isinstance(sent, dict) else None

    def _finish_merge(self, m, checked) -> None:
        """A merge Echo sent has happened: report it as done only if it landed as checked."""
        problem = self._landed_as_checked(m, checked)
        if problem and problem.startswith(UNCONFIRMED):
            # Not called done, and not forgotten: the note of what was sent stays, and the
            # next poll reads GitHub's record again.
            log.warning("PR #%s: %s", m["pr"], problem)
            return self._set(m, detail=problem[:2000])
        if problem:
            return self._merged_unexpectedly(m, problem)
        self._set(m, state="merged", merging=None)
        evidence = (f"after independent review (task #{m['review_task']})" if m['review_task']
                    else 'with review-exempt changes only (tier A)')
        msg = f"Auto-merged PR #{m['pr']} \"{m['title']}\" {evidence}."
        db.add_note(self.conn, msg, source="echo")
        log.info("PR #%s: merged", m["pr"])
        self._notify(f"Echo merged PR #{m['pr']}", m["title"])

    def _landed_as_checked(self, m, info):
        """After the merge: what GitHub recorded, against the snapshot that was checked. None
        when they agree, else what differs.

        GitHub's merge takes one condition, the head commit, so the commit that lands is always
        the reviewed one. The branch it lands in is whatever the PR names at that instant, and
        nothing GitHub offers pins that: not `gh pr merge`, not the REST or GraphQL merge. Echo
        could pin it by pushing a commit of its own with a compare-and-swap, but then main would
        take commits GitHub didn't merge, and the main tripwire and the restart both rest on
        main taking nothing else. So the last instant is covered by looking, not by locking: a
        merged PR can no longer be edited, so this record is final, and it must be the reviewed
        (and, where given, authorized) commit, branch and base. Reaching that instant takes
        write access to the repository, which can merge without Echo anyway; what Echo owes the
        owner is that such a merge is never reported as the one they authorized."""
        landed, error = None, None
        for wait in (0, 1, 3):          # GitHub answers at once; allow for a slow one
            if wait:
                time.sleep(wait)
            try:
                landed = self.pr_info(m["pr"])
            except Exception as e:  # noqa: BLE001
                landed, error = None, e
                continue
            if landed.get("state") == "MERGED":
                break
        if not landed or landed.get("state") != "MERGED":
            return (UNCONFIRMED + "GitHub accepted the merge, but Echo couldn't read back what it recorded"
                    + (f" ({error})" if error and not landed else "") + "; it will look again")
        if all(landed.get(k) == info.get(k) for k in ("headRefOid", "baseRefName", "baseRefOid")):
            return None
        return (f"GitHub recorded commit {str(landed.get('headRefOid'))[:7]} merged into "
                f"{landed.get('baseRefName')} (base {str(landed.get('baseRefOid'))[:7]}); what was checked "
                f"was commit {info['headRefOid'][:7]} into {info['baseRefName']} (base {info['baseRefOid'][:7]})")

    def _merged_unexpectedly(self, m, problem) -> None:
        """A merge that happened, but not as checked: a security event for the owner, never a
        success. Nothing here can undo it."""
        approved = "reviewed and authorized" if m["owner_approved"] else "reviewed"
        msg = (f"SECURITY: PR #{m['pr']} \"{m['title']}\" WAS MERGED, but not as it was {approved}. {problem}. "
               "The PR was edited between Echo's last look and the merge, which takes write access to the "
               "repository. Echo can't undo a merge: look at the PR and that branch at the Mac before "
               "anything is restarted or built from it.")
        alert = [f"Echo: PR #{m['pr']} merged, but NOT as authorized", problem]
        # One transaction: the state, the pinned note and the notification still owed. A stop
        # at any point leaves either all of it or the note of what was sent (judged again).
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._set(m, state="needs_owner", detail=msg[:2000], merging=None, alert_pending=json.dumps(alert))
            db.add_note(self.conn, msg[:2000], source="echo", pinned=True)
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        log.warning("PR #%s: merged, but not as checked: %s", m["pr"], problem)
        self._send_alerts()

    def _send_alerts(self) -> None:
        """Deliver security notifications that are still owed (each poll, until sent)."""
        for row in self.conn.execute("SELECT * FROM merges WHERE alert_pending IS NOT NULL").fetchall():
            try:
                title, text = json.loads(row["alert_pending"])
            except (ValueError, TypeError):
                title, text = f"Echo: PR #{row['pr']} needs you", row["detail"] or ""
            if self._notify(title, text) is False:       # not shown: still owed, the next poll tries again
                log.warning("PR #%s: security notification not delivered yet", row["pr"])
                continue
            self._set(row, alert_pending=None)

    def _wait_checks(self, m, detail, *, actionable=False):
        # This clock survives changing check details and daemon restarts. Keep the
        # verdict reusable while making failures and prolonged waits visible.
        now = time.time()
        started = m['checks_wait_started'] if m['checks_wait_started'] is not None else now
        expired = now - started >= self.conf.get('checks_timeout_seconds', 1800)
        if not self.conf.get('recover_check_waits') and (actionable or expired):
            return self._needs_owner(m, detail + ('; check wait timed out' if expired else ''))
        alerted = set(json.loads(m['checks_alerted'] or '[]'))
        notices = ({'failure'} if actionable else set()) | ({'timeout'} if expired else set())
        fresh = notices - alerted
        self._set(m, detail=detail + ('; check wait timed out; owner notified' if expired else ''),
                  checks_wait_started=started, checks_alerted=json.dumps(sorted(alerted | notices)))
        if fresh:
            message = (f"PR #{m['pr']}: {detail}. "
                       + ('Check wait timed out. ' if expired else '')
                       + 'Approved review retained; merge remains blocked. Required checks must report SUCCESS; '
                         'NEUTRAL/SKIPPED do not satisfy them.')
            db.add_note(self.conn, message, source='echo')
            self._notify(f"Echo PR #{m['pr']} needs check recovery", message)

    def _record_checks(self, m, info, files=None):
        changes = None
        if files is None and (self.conf.get('web_checks') or self.conf.get('web_optional_checks')):
            # GitHub's files list can be truncated and omits rename sources.
            # Read the immutable pinned objects locally; fetch only if missing,
            # rather than repeat a network fetch on every unchanged check poll.
            # Failure propagates: no scope decision and no merge on missing data.
            try:
                changes = self.changed_files(info)
            except subprocess.CalledProcessError:
                self.fetch(info)
                changes = self.changed_files(info)
            files = [path for _, path in changes]
        selection = check_policy.select(self.conf, files)
        checks = info.get('statusCheckRollup') or []
        names = {c.get('name') or c.get('context') for c in checks}
        snapshot = {'head': info['headRefOid'], 'base': info['baseRefOid'], 'checks': checks,
                    'missing_required': sorted(set(selection['required']) - names),
                    'check_policy': selection}
        self.conn.execute('UPDATE merges SET checks_json=?,checks_at=? WHERE id=?',
                          (json.dumps(snapshot), time.time(), m['id']))
        # Reuse this same diff for exemption/owner eligibility in the merge poll.
        return selection, changes

    def _record_findings(self, m, task, report):
        self.conn.execute('BEGIN IMMEDIATE')
        try:
            observations = report.get('non_blocking')
            if isinstance(observations, list) and observations and not self.conn.execute(
                    "SELECT 1 FROM events WHERE task_id=? AND kind='review_non_blocking'", (task['id'],)).fetchone():
                db.add_note(self.conn, f"PR #{m['pr']} review task #{task['id']} non-blocking observations: "
                            + json.dumps(observations), source='echo')
                db.event(self.conn, task['id'], 'review_non_blocking', {'observations': observations})
            if report['verdict'] == 'approve':
                self.conn.execute("UPDATE review_findings SET state='resolved',resolved_head=?,evidence=?,last_task=? "
                                  "WHERE pr=? AND state!='resolved'",
                                  (m['head_sha'], json.dumps({'review_task':task['id'],
                                   'verification': report.get('verification')}), task['id'], m['pr']))
            else:
                for finding in report['findings']:
                    fid = _finding_id(finding)
                    self.conn.execute('INSERT INTO review_findings VALUES (?,?,?,?,?,?,NULL,NULL) '
                                      'ON CONFLICT(pr,finding_id) DO UPDATE SET last_task=excluded.last_task,'
                                      "detail=excluded.detail,state='open',resolved_head=NULL,evidence=NULL",
                                      (m['pr'], fid, task['id'], task['id'], json.dumps(finding), 'open'))
            self.conn.execute('COMMIT')
        except Exception:
            self.conn.execute('ROLLBACK')
            raise

    # ------------------------------------------------------------ helpers
    def _tier(self, files):
        return 'boundary' if any(p.startswith(tuple(self.conf.get('boundary_paths', [])))
                                 for p in files) else 'standard'

    def _review_exempt(self, changes):
        if not changes or self._tier([p for _, p in changes]) == 'boundary':
            return False
        patterns = self.conf.get('review_exempt_paths', [])
        new_only = tuple(self.conf.get('review_exempt_new_paths', []))
        return all(status in ('A', 'M') and
                   (any(fnmatchcase(path, pattern) for pattern in patterns)
                    or (status == 'A' and path.startswith(new_only)))
                   for status, path in changes)

    def _rounds(self, pr):
        used = self.conn.execute(
            "SELECT COUNT(*) FROM review_attempts a JOIN merges m ON m.id=a.merge_id "
            "WHERE m.pr=? AND a.status='done'", (pr,)).fetchone()[0]
        extra = self.conn.execute(
            "SELECT COUNT(*) FROM merges WHERE pr=? AND source LIKE '%+extra-round'", (pr,)).fetchone()[0]
        return used, self.conf.get('max_rounds', 2) + extra

    def _round_limit(self, m, used):
        findings = [json.loads(r['detail']) for r in self.conn.execute(
            "SELECT detail FROM review_findings WHERE pr=? AND state='open' ORDER BY first_task,finding_id",
            (m['pr'],))]
        self._set(m, round=used)
        self._needs_owner(m, f"still not approved after {used} review rounds; "
                          f"allow one more review: echoctl automerge {m['pr']} --extra-round. "
                          f"Remaining findings: {json.dumps(findings)}")

    def _reusable_approval(self, m, info, files):
        # Consider only the latest completed verdict for these exact inputs. A
        # later rejection must not resurrect an older approval of the same tree.
        attempt = self.conn.execute(
            "SELECT a.*,m.review_task AS latest_task FROM review_attempts a JOIN merges m ON m.id=a.merge_id "
            "WHERE m.pr=? AND a.head_sha=? AND a.base_sha=? AND m.base_ref=? "
            "AND a.status='done' ORDER BY a.task_id DESC LIMIT 1",
            (m['pr'], info['headRefOid'], info['baseRefOid'], info['baseRefName'])).fetchone()
        if not attempt or attempt['author_agent'] != m['author_agent']:
            return None
        event = self.conn.execute("SELECT detail FROM events WHERE task_id=? AND kind='review_routing' "
                                  "ORDER BY id DESC LIMIT 1", (attempt['task_id'],)).fetchone()
        base_ref = json.loads(event['detail']).get('base_ref') if event else None
        if base_ref is not None:
            if base_ref != info['baseRefName']:
                return None
        elif attempt['latest_task'] != attempt['task_id']:
            # Older attempts did not persist the target branch independently.
            # Their merge row is trustworthy only while it still names that attempt.
            return None
        task = db.get(self.conn, attempt['task_id'])
        if not task or task['status'] != 'done' or task['hold'] or task['parent_id']:
            return None
        sessions = set(json.loads(attempt['author_sessions'])) | set(routing.author_sessions(self.conn, m))
        if (task['id'] == m['author_task'] or not task['session_id']
                or task['session_id'] != attempt['reviewer_session']
                or task['session_id'] in sessions or task['resume_session'] in sessions
                or task['agent'] != attempt['reviewer_agent']):
            return None
        preferred = self._reviewers().get(m['author_agent'])
        if not preferred:
            return None
        if attempt['reviewer_agent'] != preferred:
            try:
                quota = json.loads(attempt['quota_evidence'])
            except (TypeError, ValueError):
                return None
            if (attempt['reviewer_agent'] != m['author_agent']
                    or attempt['selection_reason'] != 'same_provider_fallback'
                    or not routing.fallback_allowed(self.conf, files, m['owner_approved'])
                    or not isinstance(quota, dict)
                    or not routing.quota_exhausted(quota.get(preferred), attempt['created_at'])
                    or (self._tier(files) == 'boundary' and attempt['policy'] != routing.POLICY)):
                return None
        report = json.loads(task['result_json'] or '{}')
        if (report.get('verdict') == 'approve' and report.get('findings') == []
                and report.get('commit') == info['headRefOid']):
            return task['id']
        return None

    def _same_repo(self, workspace: str) -> bool:
        """Author tasks from any workspace on the pipeline's repo (force_hq wiki PRs and
        echo_infra code PRs), never from another project."""
        try:
            return (self.cfg.workspace(workspace)["path"]
                    == self.cfg.workspace(self.conf.get("workspace", "force_hq"))["path"])
        except ValueError:
            return False

    def _reviewers(self) -> dict:
        return self.conf.get("reviewer_for", {"claude": "codex", "codex": "claude"})

    def _ineligible(self, changes) -> list[str]:
        """Changes outside eligible_paths, other than additions under eligible_new_paths."""
        any_change = tuple(self.conf.get("eligible_paths", ["wiki/"]))
        new_only = tuple(self.conf.get("eligible_new_paths", []))
        kinds = {"A": "added", "M": "modified", "D": "deleted", "T": "type changed"}
        out = []
        for status, path in changes:
            if path.startswith(any_change) or (path.startswith(new_only) and status == "A"):
                continue
            out.append(f"{path} ({kinds.get(status, status)})" if path.startswith(new_only) else path)
        return out

    def _needs_owner(self, m, reason: str) -> None:
        self._set(m, state="needs_owner", detail=reason[:2000])
        db.add_note(self.conn, f"PR #{m['pr']} \"{m['title']}\" was not merged automatically: {reason}"[:1500],
                    source="echo")
        log.info("PR #%s: needs owner (%s)", m["pr"], reason[:200])
        self._notify(f"Echo: PR #{m['pr']} needs you", reason)

    def _notify(self, title, msg) -> bool:
        from .runner import notify  # late import: runner imports this module
        return notify(self.cfg, title, msg)

    def _get(self, mid):
        return self.conn.execute("SELECT * FROM merges WHERE id=?", (mid,)).fetchone()

    def _set(self, m, **fields) -> None:
        if fields.get('state') == 'reviewing':
            fields.update(checks_wait_started=None, checks_alerted=None)
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE merges SET {cols} WHERE id=?", (*fields.values(), m["id"]))
