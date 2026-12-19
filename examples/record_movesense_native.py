"""Record with native C++ Movesense GSP acquisition and checked BrainFlow files.

python -m examples.record_movesense_native --sensor 234130000644 --seconds 60
"""
import sys
from ecg_recorder.brainflow_cli import main

if __name__ == '__main__':
    sys.argv[1:1] = ['--transport', 'native']
    main()
