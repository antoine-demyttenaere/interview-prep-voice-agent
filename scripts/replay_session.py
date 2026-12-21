"""Re-runs one step of a shared session with full LangSmith tracing, to debug it (admins only).

    docker compose exec api python scripts/replay_session.py SESSION_ID              list its saved steps
    docker compose exec api python scripts/replay_session.py SESSION_ID --step 7     re-run step 7

Why: other users' traces are masked (app/tracing.py): they show which node ran, timings, tokens
and errors, but no text. When a user ticks "Share this session with the developer", its next
traces are full, but the turns before that stay masked. This script fills that gap: the whole
state of every step is saved in the Postgres checkpoints (the "checkpointer" keeps a snapshot
after each node, under thread_id = session id), so a step can be run again from that snapshot.

- Without --step it lists the snapshots, oldest first: the step number, the node that ran next
  and the question number. No Claude call, and no text is shown.
- With --step N it calls that node's function (app/graph/nodes.py) on the snapshot's state,
  outside the graph, so the user's session is not changed: no new checkpoint is written. The
  call is traced in full in LangSmith (tag "replay"), and its result is printed. It is a real
  Claude call (it costs money) and is recorded in the usage table with no user, like the evals.

It refuses a session that its owner has not shared, unless the owner is an admin (your own
sessions). Nodes that only wait for the user (review_brief, answer) have nothing to re-run.
"""

import argparse
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from langsmith import traceable  # noqa: E402
from sqlalchemy.orm import Session as DB  # noqa: E402

from app.db.models import Interview, Session, User  # noqa: E402
from app.db.session import get_engine  # noqa: E402
from app.graph import nodes  # noqa: E402
from app.graph.build import build_graph  # noqa: E402
from app.graph.checkpointer import open_checkpointer  # noqa: E402

WAITING_NODES = {"review_brief", "answer"}  # they pause for the user (interrupt): no work to redo


def load_session(session_id: str) -> Session:
    with DB(get_engine(), expire_on_commit=False) as db:
        session = db.get(Session, uuid.UUID(session_id))
        if session is None:
            sys.exit(f"No session {session_id}")
        owner = db.get(User, db.get(Interview, session.interview_id).user_id)
        if not (session.share_for_debugging or owner.is_admin):
            sys.exit("This session is not shared: its owner has not ticked "
                     "'Share this session with the developer'. Nothing was read.")
        return session


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("session_id")
    parser.add_argument("--step", type=int, help="the step to re-run, as numbered by the list")
    args = parser.parse_args()

    session = load_session(args.session_id)
    pool, saver = open_checkpointer()
    try:
        graph = build_graph().compile(checkpointer=saver)
        config = {"configurable": {"thread_id": session.thread_id}}
        history = list(reversed(list(graph.get_state_history(config))))  # oldest first
        if not history:
            sys.exit("This session has no saved steps.")

        if args.step is None:
            print(f"{'step':>4}  {'next node':<16} question")
            for i, snap in enumerate(history):
                q = snap.values.get("q_index")
                print(f"{i:>4}  {(snap.next[0] if snap.next else '(end)'):<16} {'' if q is None else q + 1}")
            print("\nRe-run one with --step N (a real Claude call).")
            return

        if not 0 <= args.step < len(history):
            sys.exit(f"--step must be between 0 and {len(history) - 1}")
        snap = history[args.step]
        if not snap.next:
            sys.exit("Nothing runs after this step (the session ended there).")
        node = snap.next[0]
        if node in WAITING_NODES:
            sys.exit(f"Step {args.step} is '{node}', which only waits for the user: nothing to re-run.")
        if not hasattr(nodes, node):  # e.g. "__start__", LangGraph's own entry point
            sys.exit(f"Step {args.step} is '{node}', not one of our nodes: pick a later step.")

        run = traceable(name=f"replay_{node}", tags=["replay"],
                        metadata={"session_id": str(session.id), "step": args.step})(getattr(nodes, node))
        result = run(dict(snap.values))
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
        print(f"\nTraced in LangSmith as replay_{node} (tag 'replay') when LANGSMITH_TRACING=true.")
    finally:
        pool.close()


if __name__ == "__main__":
    main()
