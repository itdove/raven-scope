import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "Node.js is required for frontend graph regressions")
class SignalHistoryFrontendTests(unittest.TestCase):
    def test_inline_graph_pipeline_regressions(self):
        result = subprocess.run(
            [NODE, "--test", str(ROOT / "tests" /
                                 "test_signal_history_graph.js")],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
