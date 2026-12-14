import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from factorist.contextist_adapter import ContextistAdapter, ContextistAdapterError  # noqa: E402


def write_script(directory, body, executable=True):
    path = Path(directory) / "fake-contextist"
    path.write_text("#!" + sys.executable + "\n" + body, encoding="utf-8")
    if executable:
        path.chmod(0o755)
    return path


class AdapterErrorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)

    def adapter(self, binary):
        return ContextistAdapter(binary, self.dir / "db.sqlite", self.dir / "policy.json")

    def test_missing_binary(self):
        with self.assertRaises(ContextistAdapterError) as ctx:
            self.adapter(self.dir / "does-not-exist").call({"op": "read", "work": "w"})
        self.assertEqual(ctx.exception.code, "adapter_binary_missing")

    def test_non_executable_binary(self):
        binary = write_script(self.dir, "print('{}')\n", executable=False)
        with self.assertRaises(ContextistAdapterError) as ctx:
            self.adapter(binary).call({"op": "read", "work": "w"})
        self.assertEqual(ctx.exception.code, "adapter_binary_unexecutable")

    def test_component_error_code_wins_over_stderr(self):
        body = (
            "import json,sys\n"
            "sys.stdin.read()\n"
            "sys.stderr.write('noise\\n')\n"
            "print(json.dumps({'ok': False, 'error': {'code': 'busy', 'message': 'later'}}))\n"
        )
        binary = write_script(self.dir, body)
        with self.assertRaises(ContextistAdapterError) as ctx:
            self.adapter(binary).call({"op": "read", "work": "w"})
        self.assertEqual(ctx.exception.code, "busy")

    def test_success_with_stderr_warning_is_accepted(self):
        body = (
            "import json,sys\n"
            "sys.stdin.read()\n"
            "sys.stderr.write('warning\\n')\n"
            "print(json.dumps({'ok': True, 'result': {'head': {'revision': 1, 'generation': 1}}}))\n"
        )
        binary = write_script(self.dir, body)
        head = self.adapter(binary).initialize("w", "t", "c1")
        self.assertEqual(head, {"revision": 1, "generation": 1})

    def test_missing_head_is_protocol_error(self):
        body = (
            "import json,sys\n"
            "sys.stdin.read()\n"
            "print(json.dumps({'ok': True, 'result': {}}))\n"
        )
        binary = write_script(self.dir, body)
        with self.assertRaises(ContextistAdapterError) as ctx:
            self.adapter(binary).initialize("w", "t", "c1")
        self.assertEqual(ctx.exception.code, "adapter_protocol_error")


if __name__ == "__main__":
    unittest.main()
