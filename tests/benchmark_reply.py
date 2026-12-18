"""Offline Linux A/B test. Run with python3 tests/benchmark_reply.py BASE_DIR."""
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time


def sample(root, mode, offset):
    scripts = root / "examples/xiaodou"
    queue = [sys.executable, str(scripts / "xiaodou_queue.py")]
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp)
        fake = state / "fake.py"
        fake.write_text("import sys,time,pathlib\n"
                        "if sys.argv[1]=='send':\n"
                        "    assert sys.stdin.read()=='hello'\n"
                        "    pathlib.Path(__file__).with_suffix('.sent').write_text(str(time.monotonic()))\n")
        env = dict(os.environ, ILINK_DATA_DIR=tmp, ILINK_HOOK_STATE_DIR=tmp,
                   ILINK_CLIENT=str(fake), ILINK_WARM_POLL="0.5",
                   ILINK_QUEUE_NOTIFY="1", ILINK_EMBEDDING_MODEL_DIR="")
        if mode == "warm":
            cmd = [sys.executable, str(scripts / "xiaodou_warm.py"), "--auto-claim", "A"]
            marker = state / "ilink-warm.json"
        else:
            cmd = queue + ["check", "--auto-claim", "--wait", "4", "--total-secs", "10"]
            marker = state / "ilink-cron-relay.json"
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, env=env) as proc:
            try:
                deadline = time.monotonic() + 5
                while not marker.exists():
                    if time.monotonic() > deadline or proc.poll() is not None:
                        raise RuntimeError("waiter did not start")
                    time.sleep(.002)
                time.sleep(offset)
                msg = dict(from_user_id="A", message_id="1", context_token="dummy", text="hi")
                staged = state / "pending.tmp"
                staged.write_text(json.dumps({"msgs": [msg]}))
                start = time.monotonic()
                staged.replace(state / "ilink-pending.json")
                result = json.loads(proc.communicate(timeout=5)[0])
                claimed = time.monotonic()
                assert result["action"] == "work" and result["batch"]["claimed"]
            finally:
                if proc.poll() is None:
                    proc.kill()
        payload = dict(from_user_id="A", first_message_id="1", count=1,
                       user_text="hi", text="hello")
        output = subprocess.check_output(queue + ["reply"], input=json.dumps(payload),
                                         env=env, text=True, stderr=subprocess.PIPE, timeout=5)
        assert json.loads(output)["action"] == "sent"
        sent = float(fake.with_suffix(".sent").read_text())
        return (claimed - start) * 1000, (sent - start) * 1000


if __name__ == "__main__":
    roots = [Path(sys.argv[1]).resolve(), Path(__file__).resolve().parents[1]]
    for mode in ("cold", "warm"):
        samples = [[], []]
        for i in range(12):
            for k in (i % 2, 1 - i % 2):
                samples[k].append(sample(roots[k], mode, (i + .5) / 24))
        for label, rows in zip(("base", "new"), samples):
            claims, sends = zip(*rows)
            print(mode, label, "n", len(rows), "claim median ms", round(statistics.median(claims), 2),
                  "send median ms", round(statistics.median(sends), 2),
                  "send max ms", round(max(sends), 2), flush=True)
        print("faster pairs", sum(b[1] < a[1] for a, b in zip(*samples)), flush=True)
