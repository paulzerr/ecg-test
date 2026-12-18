"""Record Movesense ECG + acceleration directly through BrainFlow.

    python -m examples.record_movesense_brainflow --sensor 234130000644 --seconds 60
"""

from ecg_recorder.brainflow_cli import main


if __name__ == "__main__":
    main()
