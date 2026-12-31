"""Exercise the default /output contract with empty env and forbidden sockets."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


class EntryContract(unittest.TestCase):
    def test_two_offline_runs_publish_exact_original_bytes(self):
        # Intercept only /output writes so no test writes outside this workspace.
        # Each new interpreter still executes main.py with an entirely empty env.
        program = r'''
import hashlib, json, os, runpy, sys
from pathlib import Path
def audit(event, args):
    if event.startswith('socket.'):
        raise RuntimeError('network forbidden')
sys.addaudithook(audit)
assert dict(os.environ) == {}, 'test environment must be empty'
writes, dirs, modes = {}, [], []
def mkdir(path, *args, **kwargs):
    assert path.as_posix() == '/output'
    dirs.append(str(path))
def write(path, data):
    assert path.as_posix() == '/output/PREDICTED.json'
    writes['PREDICTED.json'] = bytes(data)
    return len(data)
def chmod(path, mode):
    modes.append(mode)
old = Path.mkdir, Path.write_bytes, Path.chmod
Path.mkdir, Path.write_bytes, Path.chmod = mkdir, write, chmod
try:
    runpy.run_path(sys.argv[1], run_name='__main__')
finally:
    Path.mkdir, Path.write_bytes, Path.chmod = old
assert len(dirs) == 1 and modes == [0o644]
expected = Path(sys.argv[1]).with_name('PREDICTED.json').read_bytes()
assert writes == {'PREDICTED.json': expected}
print(json.dumps({'bytes': len(expected), 'sha256': hashlib.sha256(writes['PREDICTED.json']).hexdigest()}))
'''
        results = []
        for _ in range(2):
            result = subprocess.run([sys.executable, '-B', '-P', '-s', '-c', program, str(ROOT / 'main.py')],
                cwd=ROOT, env={}, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            results.append(json.loads(result.stdout))
        expected = (ROOT / 'PREDICTED.json').read_bytes()
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0]['sha256'], hashlib.sha256(expected).hexdigest())


if __name__ == '__main__':
    unittest.main()
