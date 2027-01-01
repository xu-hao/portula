"""Durable exit reconciliation for explicitly enrolled, routed Linux assignments."""

import argparse
from collections.abc import Callable, Mapping
import io
import json
import os
import re
from pathlib import Path
import subprocess
import shutil
import sys
import time
from typing import TextIO

from .files import atomic_write, refuse_symlink
from .process import ancestor_pids
from .quota import parse_usage_snapshot
from .state import store_locked
from .store import BatonStore
from .validation import PortulaError

POLL_SECONDS = 5
_IDENTITY = ("node_id", "created_at", "host", "session_id", "role", "project", "baton")
_PANE = ("PORTULA_COORD_MANAGED", "PORTULA_BATON_NAME", "PORTULA_BATON_ROLE",
         "PORTULA_BATON_GENERATION", "PORTULA_HOST", "PORTULA_SESSION_ID",
         "PORTULA_PROJECT_LAUNCH_ID", "PORTULA_ROLE", "PORTULA_PROJECT", "PORTULA_LABEL",
         "PORTULA_PARENT_NODE", "CLAUDE_SESSION_ID", "CODEX_THREAD_ID",
         "AGY_CONVERSATION_ID", "ANTIGRAVITY_CONVERSATION_ID")


def _birth(pid: int) -> str | None:
    """Linux start ticks disambiguate process generations. Include the boot in the identity."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
    if len(fields) < 20:
        raise PortulaError("incomplete process identity")
    if fields[0] in (b"Z", b"X"):
        return None
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip() + ":" + fields[19].decode()


def _enroll(args: argparse.Namespace, store: BatonStore, jobs: dict, cwd: Path, env: Mapping[str, str]) -> dict:
    """Wait for the normal host hook, without ever inferring a session from recency."""
    launch_birth = _birth(args.pid)
    if not launch_birth:
        raise PortulaError("recover: launch already ended; inspect its output and do not relaunch")
    deadline = time.monotonic() + 30
    while True:
        nodes = {n["node_id"]: n for n in store.list_org_nodes()}
        if not args.node:
            for row in nodes.values():
                if row["status"] != "active" or not row["pid"] or not row["session_id"]:
                    continue
                if row["pid"] == args.pid or args.pid in ancestor_pids(row["pid"]):
                    args.node = row["node_id"]
                    break
        if args.node:
            return _track(args, store, jobs, cwd, env)
        if _birth(args.pid) != launch_birth or time.monotonic() >= deadline:
            raise PortulaError("recover: verify missing session registration; do not duplicate the launch")
        time.sleep(0.1)


def _held(text: str) -> bool:
    """Conservative fallback for an active row whose checkpoint records an unresolved hold."""
    return bool(re.search(
        r"\b(?:waiting|paused|parked|do not (?:resume|restart)|owner (?:question|decision|approval|ruling)"
        r"|pending[ _-]+question|unanswered[ _-]+question|approval required|awaiting (?:the )?owner|trust prompt|payment required|blocked by owner)\b",
        text, re.IGNORECASE,
    ))


def _gated(chain: list[dict], jobs: dict) -> bool:
    """Consult each registered charter at exit and after probes, even if its org row is stale."""
    if any(row["status"] != "active" for row in chain):
        return True
    for row in chain:
        binding = jobs.get(row["node_id"], {})
        if (binding.get("pending_question") or _held(row["label"] or "")
                or _held(binding.get("checkpoint", "")) or _held(binding.get("key", ["", "", ""])[2])):
            return True
        if not binding:
            continue
        if not binding.get("registry"):
            return True
        charter_file = Path(binding["registry"])
        refuse_symlink(charter_file)
        registry = json.loads(charter_file.read_text(encoding="utf-8"))
        charter = registry["projects"][row["project"]]
        # The first hook assigns the actual org ID during launch. A reserved charter
        # can already bind the approved project route before that session exists.
        assigned = charter.get("org_node_id")
        handle = charter.get("handle")
        root = next((n for n in chain if n["role"] == "project-coordinator"), None)
        if not root:
            return True
        if assigned is None:
            bound = jobs.get(root["node_id"], {})
            if (not bound or not isinstance(handle, dict) or handle.get("kind") != "agr-route"
                    or handle.get("id") != bound.get("route")):
                return True
        elif assigned != root["node_id"]:
            return True
        if (registry.get("baton") != row["baton"] or charter.get("status") != "active"
                or "pending_question" not in charter or charter["pending_question"] is not None):
            return True
        tasks = charter.get("tasks")
        if not isinstance(tasks, dict):
            return True
        task = tasks.get(binding["key"][2])
        if not isinstance(task, dict) or "pending_question" not in task:
            return True
        for area in (charter, charter.get("charter", {}), task):
            if not isinstance(area, dict) or area.get("pending_question") is not None:
                return True
            if area.get("status", "active") != "active":
                return True
    return False


def _watching(job: dict) -> bool:
    return job["state"] in ("watching", "resumed")


def _track(
    args: argparse.Namespace, store: BatonStore, jobs: dict, cwd: Path, env: Mapping[str, str]
) -> dict:
    nodes = {n["node_id"]: n for n in store.list_org_nodes()}
    node = nodes.get(args.node)
    if not node or node["status"] != "active" or node["source"] == "baton" or not node["host"]:
        raise PortulaError("recover: track an active delegated host row")
    if args.pid < 1 or not args.task.strip() or not args.checkpoint.strip() or not args.route.startswith("route-"):
        raise PortulaError("recover: give the stable task, full route ID and latest checkpoint")
    birth = _birth(args.pid)
    if not birth:
        raise PortulaError("recover: record the live launch PID before it exits")
    registry = str((cwd / args.registry).absolute()) if args.registry else None
    if not node.get("project") or not node.get("parent_node_id"):
        raise PortulaError("recover: require a scoped project and delegated parent")
    if any(n["status"] != "active" for n in _ancestry(node, nodes)):
        raise PortulaError("recover: verify the active coordinator chain before enrollment")
    key = [node["baton"], node["project"], args.task]
    for other in jobs.values():
        if other["node_id"] == args.node:
            if (other["key"] != key or other["route"] != args.route or other["birth"] != birth
                    or other["pid"] != args.pid or any(other[k] != node[k] for k in _IDENTITY)):
                raise PortulaError("recover: inspect and stop the previous binding before reassignment")
            if args.answered:
                other["pending_question"] = None
            elif args.pending_question:
                other["pending_question"] = args.pending_question
            if registry:
                if other.get("registry") not in (None, registry):
                    raise PortulaError("recover: verify the previous registry before switching project files")
                other["registry"] = registry
            other["checkpoint"] = args.checkpoint
            return other
        if (other["key"] == key or other["route"] == args.route
                or (other["birth"] == birth and other["pid"] == args.pid)):
            raise PortulaError("recover: assignment already owned by " + other["node_id"])
    if args.answered:
        raise PortulaError("recover: cannot clear an unregistered owner question")
    if not registry:
        raise PortulaError("recover: require the current private portfolio registry before enrollment")
    # Preserve the launch claim across a route resume, without saving the host's environment.
    entries = Path(f"/proc/{args.pid}/environ").read_bytes().split(b"\0")
    launch = next((item.split(b"=", 1)[1].decode() for item in entries
                   if item.startswith(b"PORTULA_PROJECT_LAUNCH_ID=")), None)
    if node["role"] == "project-coordinator":
        expected = {
            "PORTULA_PROJECT": node["project"], "PORTULA_PARENT_NODE": node["parent_node_id"],
            "PORTULA_ROLE": node["role"], "PORTULA_LABEL": node["label"],
        }
        if (not launch or not store.owns_project_launch(launch_id=launch, node_id=args.node)
                or any(f"{k}={v}".encode() not in entries for k, v in expected.items())):
            raise PortulaError("recover: verify project, launch ID, parent and label before tracking")
    if _birth(args.pid) != birth:
        raise PortulaError("recover: launch changed during registration")
    job = {**{k: node[k] for k in _IDENTITY}, "key": key, "route": args.route,
            "pid": args.pid, "birth": birth, "launch": launch, "cwd": str(cwd.resolve()),
            "checkpoint": args.checkpoint, "state": "watching"}

    job.update(registry=registry, pending_question=args.pending_question or None)
    if (not job["pending_question"] and _gated(_ancestry(node, nodes), {**jobs, args.node: job})):
        raise PortulaError("recover: require a confirmed active project and explicitly cleared owner question")
    route = _checked_route(job, env)
    worker = route.get("worker_process")
    if not isinstance(worker, dict) or type(worker.get("pid")) is not int:
        raise PortulaError("recover: require an attached route with worker process evidence")
    if (route.get("run_state") != "running" or route.get("worker_alive") is not True
            or args.pid not in [worker["pid"], *ancestor_pids(worker["pid"])] or _birth(args.pid) != birth):
        raise PortulaError("recover: route is not attached to this live launch")
    if (node["role"] != "project-coordinator" and node["pid"] is not None
            and args.pid not in [node["pid"], *ancestor_pids(node["pid"])]):
        raise PortulaError("recover: verify the worker row against the launch")
    job["worker"] = worker
    job["worker_birth"] = _birth(worker["pid"])
    if not job["worker_birth"]:
        raise PortulaError("recover: verify the route worker is running before registration")
    return job


def _agr(job: dict, env: Mapping[str, str], *args: str) -> dict:
    exe = shutil.which("agr", path=env.get("PATH"))
    if not exe:
        raise PortulaError("recover: agroute unavailable; restore it before rearming")
    result = subprocess.run(
        [exe, *args, "--json"], cwd=job["cwd"], env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=30, check=True,
    )
    reply = json.loads(result.stdout)
    if not isinstance(reply, dict):
        raise PortulaError("invalid route reply")
    return reply


def _ancestry(node: dict, nodes: dict) -> list[dict]:
    chain = [node]
    while chain[-1]["parent_node_id"]:
        parent = nodes.get(chain[-1]["parent_node_id"])
        if not parent or parent in chain:
            raise PortulaError("verify the parent chain")
        chain.append(parent)
    if chain[-1]["source"] != "baton" or chain[-1]["baton"] != node["baton"]:
        raise PortulaError("verify the assignment root")
    return chain


def _checked_route(job: dict, env: Mapping[str, str]) -> dict:
    route = _agr(job, env, "show", job["route"])
    if (route.get("route_id") != job["route"] or route.get("target_agent") != job["host"]
            or route.get("superseded_by") or route.get("outcome") or route.get("contradictions")):
        raise PortulaError("reconcile route identity, successor and outcome")
    if route.get("agent_id") and job["session_id"] and route["agent_id"] != job["session_id"]:
        raise PortulaError("verify the exact route conversation before delivery")
    if "worker" in job and job["worker"] != route.get("worker_process"):
        raise PortulaError("worker changed; reconcile the recorded successor first")
    return route


def _eligible(job: dict, env: Mapping[str, str], route: dict) -> None:
    if (route.get("route_status") != "routed" or route.get("needs_review") is not False
            or route.get("price_request") or route.get("approval_required")
            or route.get("cap_met") is False or route.get("model_mismatch")):
        raise PortulaError("route closed or requires review; obtain a fresh eligible plan")
    agents = parse_usage_snapshot(_agr(job, env, "usage", "show"))["agents"]
    info = agents.get(job["host"])
    if (not info or not info["enabled"] or info["rate_limited"] or info["cooldown_until"]
            or not info["eligible_as_host_native"] or (info["effective_headroom_pct"] or 0) <= 0):
        raise PortulaError("route quota unavailable; re-evaluate after quota refresh")


def _send(job: dict, node: dict, env: Mapping[str, str], message: str) -> dict:
    child = {k: v for k, v in env.items() if k not in _PANE}
    child.update(PORTULA_ROLE=node["role"], PORTULA_PARENT_NODE=node["parent_node_id"],
                 PORTULA_PROJECT=node["project"] or "", PORTULA_LABEL=node["label"] or "")
    if job["launch"]:
        child["PORTULA_PROJECT_LAUNCH_ID"] = job["launch"]
    reply = _agr(job, child, "send", job["route"], message)
    if reply.get("route_id") != job["route"]:
        raise PortulaError("uncertain delivery; inspect the route before reassignment")
    if reply.get("mode") == "resumed":
        pid = reply.get("exec_pid")
        birth = _birth(pid) if type(pid) is int and pid > 0 else None
        if not birth or reply.get("session_id") != job["session_id"]:
            raise PortulaError("verify resumed session and process before reassignment")
        job.update(pid=pid, birth=birth)
    elif reply.get("mode") != "live":
        raise PortulaError("verify delivery before reassignment")
    return reply


def _reconcile(job: dict, jobs: dict, store: BatonStore, env: Mapping[str, str], save: Callable[[], None]) -> None:
    if _birth(job["pid"]) == job["birth"]:
        return
    nodes = {n["node_id"]: n for n in store.list_org_nodes()}
    node = nodes.get(job["node_id"])
    if not node or any(node[k] != job[k] for k in _IDENTITY):
        raise PortulaError("assignment changed; verify its current owner")
    chain = _ancestry(node, nodes)
    if _gated(chain, jobs):
        job["state"] = "parked"
        return
    if _birth(job["worker"]["pid"]) == job["worker_birth"]:
        return
    route = _checked_route(job, env)
    if route.get("worker_alive") is True or route.get("run_state") == "running":
        raise PortulaError("adopt the surviving route worker before rearming")
    if route.get("worker_alive") is not False or route.get("run_state") != "ended":
        raise PortulaError("uncertain route exit; check worker and route")
    for other in nodes.values():
        if (other["node_id"] != node["node_id"] and other["project"] == node["project"]
                and other["baton"] == node["baton"] and other["status"] in ("active", "waiting")
                and (other["role"] == node["role"] == "project-coordinator"
                     or (node["label"] and other["label"] == node["label"] and other["role"] == node["role"]))):
            raise PortulaError("check another potential task owner " + other["node_id"])
    owner = job
    for parent in chain[1:]:
        candidate = jobs.get(parent["node_id"])
        if candidate and _birth(candidate["pid"]) == candidate["birth"]:
            if any(parent[k] != candidate[k] for k in _IDENTITY):
                raise PortulaError("coordinator identity changed; verify current assignment")
            owner = candidate
            route = _checked_route(owner, env)
            if route.get("run_state") != "running":
                raise PortulaError("verify the coordinator's live route")
            break
    if owner is job and job["role"] != "project-coordinator" and len(chain) > 1:
        delegated = [n for n in chain[1:] if n["source"] != "baton"]
        if delegated:
            raise PortulaError("restore the supervising coordinator and give it the deferred assignment")
    if owner["role"] == "project-coordinator" and not store.owns_project_launch(
        launch_id=owner["launch"], node_id=owner["node_id"]
    ):
        raise PortulaError("project launch transferred; verify successor before reassignment")
    if not owner["session_id"]:
        raise PortulaError("no exact session; coordinator must resolve a fresh plan")
    _eligible(owner, env, route)
    # Recheck after external probes. A changed scope or stop wins before claiming.
    latest = {n["node_id"]: n for n in store.list_org_nodes()}
    before = [n for n in nodes.values() if n["baton"] == job["baton"]]
    after = [n for n in latest.values() if n["baton"] == job["baton"]]
    if before != after:
        return
    if _gated(chain, jobs):
        job["state"] = "parked"
        return
    message = (
        f"Recover {job['key'][2]} in {job['project']} ({job['node_id']}, {job['route']}). "
        f"Last checkpoint: {job['checkpoint']}. Verify tracker, claims, worktree, reviews and retained "
        "check/landing IDs before continuing. Keep pending jobs and owner gates. Reconcile existing "
        "owners first. Resume the exact route or use normal approved routing for one successor."
    )
    # A crash between dispatch and acknowledgement must not cause a second send.
    job.update(state="dispatching", owner=owner["node_id"],
               reason="Receipt unconfirmed", next="Inspect delivery and owner before reassignment")
    save()
    reply = _send(owner, nodes[owner["node_id"]], env, message)
    if owner is job:
        if reply["mode"] != "resumed":
            raise PortulaError("route already live; inspect its worker")
        # A positive receipt and a fresh generation of this very route are both required.
        generation = {k: v for k, v in job.items() if k != "worker"}
        fresh = _checked_route(generation, env)
        worker = fresh.get("worker_process")
        if (not isinstance(worker, dict) or type(worker.get("pid")) is not int
                or job["pid"] not in [worker["pid"], *ancestor_pids(worker["pid"])]
                or fresh.get("run_state") != "running" or fresh.get("worker_alive") is not True):
            raise PortulaError("adopt the confirmed resume after its route worker attaches")
        birth = _birth(worker["pid"])
        if not birth or worker == job["worker"] or _birth(job["pid"]) != job["birth"]:
            raise PortulaError("confirm the replacement worker generation")
        job.update(state="resumed", worker=worker, worker_birth=birth,
                   deliveries=job.get("deliveries", 0) + 1)
    else:
        if reply["mode"] != "live":
            raise PortulaError("coordinator changed during delivery; verify receipt")
        job["state"] = "handed-back"
    job["mode"] = reply["mode"]
    job.pop("reported", None)
    job.pop("reason", None)
    job.pop("next", None)


def _arm(store: BatonStore, env: Mapping[str, str], jobs: dict) -> None:
    """One detached poller survives a pane switch. Called with the registry locked."""
    if not any(_watching(job) for job in jobs.values()):
        return
    root = store.roots.state_root
    watcher = root / "recovery-watcher.json"
    refuse_symlink(watcher)
    if watcher.exists():
        previous = json.loads(watcher.read_text(encoding="utf-8"))
        if _birth(previous["pid"]) == previous["birth"]:
            return
    child = {k: v for k, v in env.items() if k not in _PANE}
    child["PORTULA_STATE_DIR"] = str(root)
    # Keep no terminal descriptors or parent session. Work is always read back from the store.
    proc = subprocess.Popen(
        [sys.executable, "-m", "portula", "recover", "watch"],
        cwd=root.parent, env=child, start_new_session=True, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    birth = _birth(proc.pid)
    if not birth:
        raise PortulaError("recover: watcher exited during startup; use recover scan")
    atomic_write(watcher, json.dumps({"pid": proc.pid, "birth": birth}))


def rearm_on_start(store: BatonStore, env: Mapping[str, str]) -> None:
    """A pane may have been away through both exits. Every armed watch scans before its first sleep."""
    if sys.platform == "linux" and (store.roots.state_root / "recovery.json").is_file():
        recover(store, argparse.Namespace(operation="arm"), Path.cwd(), env, io.StringIO())


def recover(store: BatonStore, args: argparse.Namespace, cwd: Path, env: Mapping[str, str], out: TextIO) -> None:
    try:
        _operate(store, args, cwd, env, out)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as exc:
        raise PortulaError(f"recover: verify local state and the recorded route ({exc})") from exc


def _operate(store: BatonStore, args: argparse.Namespace, cwd: Path, env: Mapping[str, str], out: TextIO) -> None:
    if sys.platform != "linux":
        raise PortulaError("recover: detached recovery requires Linux process identity")
    import fcntl

    env = {**env, "PORTULA_STATE_DIR": str(store.roots.state_root)}
    path = store.roots.state_root / "recovery.json"
    lock = path.with_suffix(".lock")
    with store_locked(store.roots, write=True):
        refuse_symlink(lock)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as handle:
        while True:
            fcntl.flock(handle, fcntl.LOCK_EX)
            refuse_symlink(path)
            jobs = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

            def save() -> None:
                atomic_write(path, json.dumps(jobs) + "\n")

            if args.operation == "track":
                binding = _enroll(args, store, jobs, cwd, env)
                jobs[args.node] = binding
                save()
            elif args.operation == "stop":
                if args.node not in jobs:
                    raise PortulaError("recover: unknown binding; check recover status before stopping")
                jobs.pop(args.node)
                save()
            elif args.operation in ("scan", "watch"):
                for job in jobs.values():
                    if not _watching(job):
                        continue
                    previous = (job["state"], job["birth"])
                    try:
                        _reconcile(job, jobs, store, env, save)
                    except (OSError, ValueError, subprocess.SubprocessError, PortulaError, KeyError, TypeError, AttributeError) as exc:
                        job.update(state="blocked", reason=str(exc),
                                   next="Verify delivery, quota, permissions and owner before rearming or routing a successor")
                    if (job["state"], job["birth"]) != previous:
                        job.pop("reported", None)
                        save()
                        print(json.dumps(job), file=out, flush=True)
            if args.operation == "arm" or (args.operation == "track" and args.watch):
                _arm(store, env, jobs)
            if args.operation == "wait":
                for job in jobs.values():
                    if job["state"] in ("blocked", "dispatching", "handed-back", "resumed") and not job.get("reported"):
                        job["reported"] = True
                        save()
                        print(json.dumps(job), file=out, flush=True)
                        return
            if args.operation not in ("watch", "wait") or not any(_watching(j) for j in jobs.values()):
                if args.operation == "watch":
                    watcher = path.with_name("recovery-watcher.json")
                    refuse_symlink(watcher)
                    if watcher.exists() and json.loads(watcher.read_text())["pid"] == os.getpid():
                        watcher.unlink()
                if args.operation in ("track", "status", "stop"):
                    print(json.dumps(jobs), file=out)
                return
            fcntl.flock(handle, fcntl.LOCK_UN)
            time.sleep(POLL_SECONDS)
