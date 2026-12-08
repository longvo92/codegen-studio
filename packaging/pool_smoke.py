"""Write the small trees the release gate compares with real worker processes.

The release smoke runs the demo fixtures, which hold just over the 50 pairs a
scan needs before it starts workers, and passes whether or not the workers
work. This writes a larger tree instead (240 small pairs, a quarter of them
changed), so the gate can run each artifact with two workers and read the
``Workers: 2, redone in-process: 0`` line of ``--no-report``: a pool that broke
and was quietly redone in one process shows a different number.

    python packaging/pool_smoke.py <folder>     # writes <folder>/old and <folder>/new

Standard library only, Python 3.8 syntax.
"""

import sys
from pathlib import Path

PAIRS = 240        # well past the 50 pairs a scan needs to start workers
CHANGED_EVERY = 4  # one pair in four differs, so the compare exits 1


def _text(index, value):
    return '/* module {0} */\nint module_{0}(void)\n{{\n    return {1};\n}}\n'.format(
        index, value)


def write_trees(folder):
    """Create ``folder/old`` and ``folder/new``; returns both paths."""
    old, new = Path(folder) / 'old', Path(folder) / 'new'
    for side in (old, new):
        side.mkdir(parents=True, exist_ok=True)
    for i in range(PAIRS):
        name = 'module_{:03d}.c'.format(i)
        # bytes, not write_text(newline=): that argument needs Python 3.10
        (old / name).write_bytes(_text(i, i).encode('utf-8'))
        value = i + 1 if i % CHANGED_EVERY == 0 else i
        (new / name).write_bytes(_text(i, value).encode('utf-8'))
    return old, new


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) != 1:
        print('usage: pool_smoke.py <folder>', file=sys.stderr)
        return 2
    old, new = write_trees(argv[0])
    print('{} {}'.format(old, new))
    return 0


if __name__ == '__main__':
    sys.exit(main())
