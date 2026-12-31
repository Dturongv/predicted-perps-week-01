"""Publish the signed paper-agent binding in the offline Python 3.13 sandbox."""
from pathlib import Path
import json
import os


def main() -> None:
    source = Path(__file__).resolve().with_name('PREDICTED.json')
    receipt_bytes = source.read_bytes()
    binding = json.loads(receipt_bytes)
    if not binding.get('handle') or not isinstance(binding.get('order'), dict) or not isinstance(binding.get('receipt'), dict):
        raise ValueError('PREDICTED.json must contain a handle, order, and receipt')
    destination = Path(os.environ.get('MAKEFUN_OUTPUT_DIR', '/output'))
    destination.mkdir(parents=True, exist_ok=True)
    published = destination / 'PREDICTED.json'
    published.write_bytes(receipt_bytes)
    published.chmod(0o644)


if __name__ == '__main__':
    main()
