"""Claim and run a journaled connector independently of the scheduler."""

import json
import struct
import subprocess
import sys
from pathlib import Path

from .checkpoint_effects import checkpoint_effect_result, complete_checkpoint_effect, dispatch_checkpoint_effect
from .sessions import Sessions
from .workflow_capabilities import MAX_LOCAL_MODEL_INPUT_BYTES, run_connector, validate_connector


def launch(sessions, run_id, index, node, *, parent="", branch="", input_text=None):
    payload = input_text.encode("utf-8") if input_text is not None else None
    if payload is not None and len(payload) > MAX_LOCAL_MODEL_INPUT_BYTES:
        raise ValueError("The selected input exceeds the local workflow model size limit.")
    with sessions.connect() as connection:
        if branch:
            row = connection.execute("""
                SELECT executor_token FROM workflow_parallel_dispatches
                WHERE run_id = ? AND step = ? AND parent = ? AND branch = ? AND path = ?
            """, (run_id, index, parent, branch, node)).fetchone()
        else:
            row = connection.execute("""
                SELECT executor_token FROM workflow_checkpoint_effects WHERE run_id = ? AND step = ? AND node = ?
            """, (run_id, index, node)).fetchone()
    if row is None or not row["executor_token"]:
        raise ValueError("The detached connector authorization was not recorded.")
    token = row["executor_token"]
    command = [
        sys.executable, "-I", "-c",
        "import runpy, sys; sys.path.insert(0, sys.argv.pop()); "
        "runpy.run_module('quark.checkpoint_executor', run_name='__main__', alter_sys=True)",
        str(sessions.directory.resolve()), run_id, str(index), node, parent, branch, token,
        "local_model" if payload is not None else "sandbox_check",
        str(Path(__file__).resolve().parent.parent),
    ]
    # Do not use subprocess.run or a context manager here. An interrupted
    # parent must neither terminate the executor nor wait for it to exit.
    worker = subprocess.Popen(command, start_new_session=True,
                              stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if payload is not None:
        # Frame the input before the executor claims the action. If the
        # scheduler dies midway through the write, the child must not submit it.
        with worker.stdin as stream:
            stream.write(struct.pack(">I", len(payload)))
            stream.write(payload)
    worker.wait()
    with sessions.connect() as connection:
        if branch:
            row = connection.execute("""
                SELECT executor_receipt FROM workflow_parallel_dispatches
                WHERE run_id = ? AND step = ? AND parent = ? AND branch = ? AND path = ? AND executor_claimed = 1
            """, (run_id, index, parent, branch, node)).fetchone()
            if row is not None and row["executor_receipt"] is not None:
                mode, receipt = json.loads(row["executor_receipt"])
                return checkpoint_effect_result(mode, receipt), (mode, receipt)
        else:
            row = connection.execute("""
                SELECT mode, receipt FROM workflow_checkpoint_effects
                WHERE run_id = ? AND step = ? AND node = ? AND executor_claimed = 1
            """, (run_id, index, node)).fetchone()
            if row is not None and row["receipt"] is not None:
                return checkpoint_effect_result(row["mode"], json.loads(row["receipt"]))
    raise ValueError("The detached connector did not save a successful receipt.")


def execute(sessions, run_id, index, node, parent="", branch="", *, token, input_text=None):
    kind = "local_model" if input_text is not None else "sandbox_check"
    with sessions.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if branch:
            parameters = run_id, index, parent, branch, node
            updated = connection.execute("""
                UPDATE workflow_parallel_dispatches SET executor_claimed = 1
                WHERE run_id = ? AND step = ? AND parent = ? AND branch = ? AND path = ? AND kind = ?
                    AND executor_token = ? AND executor_claimed = 0 AND executor_spec IS NOT NULL AND executor_receipt IS NULL
                    AND EXISTS (SELECT 1 FROM job_runs WHERE id = ? AND status = 'running'
                                AND cancel_requested = 0 AND recorded_step = ? AND parallel_checkpoint_pending = ?)
            """, (*parameters, kind, token, run_id, index, parent))
            row = connection.execute("""
                SELECT executor_spec FROM workflow_parallel_dispatches
                WHERE run_id = ? AND step = ? AND parent = ? AND branch = ? AND path = ?
            """, parameters).fetchone()
        else:
            updated = connection.execute("""
                UPDATE workflow_checkpoint_effects SET executor_claimed = 1
                WHERE run_id = ? AND step = ? AND node = ? AND kind = ? AND executor_claimed = 0
                    AND executor_token = ? AND executor_spec IS NOT NULL AND receipt IS NULL
                    AND EXISTS (SELECT 1 FROM job_runs WHERE id = ? AND status = 'running'
                                AND cancel_requested = 0 AND recorded_step = ? AND execution_fingerprint IS NOT NULL)
            """, (run_id, index, node, kind, token, run_id, index - 1))
            row = connection.execute("""
                SELECT executor_spec FROM workflow_checkpoint_effects WHERE run_id = ? AND step = ? AND node = ?
            """, (run_id, index, node)).fetchone()
        if not updated.rowcount or row is None:
            raise ValueError("The detached connector has no unclaimed dispatch authorization.")
    workspace, step = json.loads(row["executor_spec"])
    if step["type"] != kind:
        raise ValueError("The detached connector does not match its dispatch authorization.")
    validate_connector(kind, step)
    if Path(workspace).resolve(strict=True) != Path(workspace):
        raise ValueError("The approved workflow workspace changed.")
    values = {step["from"]: input_text} if input_text is not None else {}

    def dispatch():
        return run_connector(Path(workspace), kind, step, values)

    _, receipt = dispatch_checkpoint_effect(step, dispatch, None, return_receipt=True)
    with sessions.connect() as connection:
        if branch:
            completed = connection.execute("""
                UPDATE workflow_parallel_dispatches SET executor_receipt = ?
                WHERE run_id = ? AND step = ? AND parent = ? AND branch = ? AND path = ?
                    AND executor_claimed = 1 AND executor_receipt IS NULL
                    AND EXISTS (SELECT 1 FROM job_runs WHERE id = ? AND status IN ('running', 'interrupted')
                                AND cancel_requested = 0 AND recorded_step = ? AND parallel_checkpoint_pending = ?)
            """, (json.dumps([step["checkpoint_output"], receipt]), *parameters, run_id, index, parent))
            if not completed.rowcount:
                raise ValueError("Could not durably record the detached parallel connector result.")
        else:
            complete_checkpoint_effect(connection, run_id, index, node, step, receipt, detached=True)


def read_model_input(stream):
    header = stream.read(4)
    if len(header) != 4:
        raise ValueError("The detached model input was interrupted before dispatch.")
    length, = struct.unpack(">I", header)
    if length > MAX_LOCAL_MODEL_INPUT_BYTES:
        raise ValueError("The selected input exceeds the local workflow model size limit.")
    payload = stream.read(length)
    if len(payload) != length or stream.read(1):
        raise ValueError("The detached model input was interrupted or invalid.")
    return payload.decode("utf-8")


if __name__ == "__main__":
    try:
        directory, run_id, index, node, parent, branch, token, kind = sys.argv[1:]
        if kind not in {"sandbox_check", "local_model"}:
            raise ValueError("Unsupported detached connector.")
        source = read_model_input(sys.stdin.buffer) if kind == "local_model" else None
        execute(Sessions(Path(directory)), run_id, int(index), node, parent, branch, token=token, input_text=source)
    except (OSError, ValueError):
        sys.exit(1)
