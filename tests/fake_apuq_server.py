"""Own and reap the real server used by the docker stand-in; not a product launcher."""
from pathlib import Path
import signal
import subprocess
import sys


def main():
    receipt = Path(sys.argv[1])
    child = None
    stopping = False

    def terminate(signum, frame):
        nonlocal stopping
        stopping = True
        if child is not None:
            try:
                child.terminate()
            except ProcessLookupError:
                pass

    signal.signal(signal.SIGTERM, terminate)
    # Ready only now: a SIGTERM before this line would take the default action and kill the supervisor before it
    # could reap its server and publish 'reaped' (cycle-6 Mac: a slow first start). The stand-in's start() waits
    # for this marker, so its teardown never signals a supervisor that cannot handle it yet.
    Path(str(receipt) + '.ready').write_text('ready')
    child = subprocess.Popen([sys.executable, '-m', 'apuq', 'serve', *sys.argv[2:]])
    if stopping:
        terminate(signal.SIGTERM, None)
    child.wait()
    # Publication follows wait/reap, including a server that exits on its own.
    receipt.write_text('reaped')


if __name__ == '__main__':
    main()
