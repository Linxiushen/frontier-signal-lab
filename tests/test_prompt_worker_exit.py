"""The scoring worker may exit while the supervisor is enumerating its children."""

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch


@unittest.skipUnless(importlib.util.find_spec("psutil"), "the study supervisor uses psutil")
class WorkerExitTest(unittest.TestCase):
    def test_exit_during_child_enumeration_preserves_worker_receipt(self):
        experiments = Path(__file__).resolve().parents[1] / "experiments"
        with patch.object(sys, "path", [str(experiments), *sys.path]):
            import run_arc_prompt_budget as runner

        for code in (0, 7):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                worker = MagicMock()
                worker.__enter__.return_value = worker
                worker.returncode = None
                worker.poll.side_effect = lambda: worker.returncode
                root = MagicMock()
                root.memory_info.return_value.rss = 4096

                def children(*args, **kwargs):
                    if root.children.call_count == 1:
                        return []
                    worker.returncode = code
                    raise runner.psutil.NoSuchProcess(42)

                root.children.side_effect = children
                limits = dict(sampled_process_tree_rss_cap_bytes=65536, max_wall_seconds_per_phase=10,
                              max_artifact_bytes=65536)
                with patch.object(runner.subprocess, "Popen", return_value=worker), \
                     patch.object(runner.psutil, "Process", return_value=root), patch.object(runner.time, "sleep"):
                    raw = Path(directory)
                    if code:
                        with self.assertRaisesRegex(RuntimeError, "fixture stopped"):
                            runner.phase(["fixture"], "fixture", raw, limits, {})
                    else:
                        runner.phase(["fixture"], "fixture", raw, limits, {})
                    job = json.loads((raw / "fixture-job.json").read_bytes())
                    self.assertEqual((job["exit_code"], job["peak_tree_rss_bytes"], job["samples"]), (code, 4096, 1))
                    self.assertIsNone(job["stopped_for"])


if __name__ == "__main__":
    unittest.main()
