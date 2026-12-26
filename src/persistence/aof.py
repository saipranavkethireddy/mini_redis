import asyncio
import fcntl
import logging
import sys
import os
from pathlib import Path

from src.protocol.resp_encoder import RESPEncoder
from src.protocol.resp_parser import RESPParser


class AppendOnlyFile:
    """
    Append Only File (AOF) persistence and recovery.

    Every command is stored using RESP encoding.
    Commands can later be replayed to reconstruct the store.
    """

    def __init__(self, filepath="appendonly.aof"):
        self.filepath = Path(filepath)

        # Open in binary append mode.
        # Creates the file if it doesn't exist.
        self.file = open(self.filepath, "ab")
        self._pending = None

    def append(self, command: list):
        """Buffer a command in the log file without syncing to disk yet."""
        if command:
            self.file.write(RESPEncoder.encode(command))

    def commit(self) -> "asyncio.Future":
        """Group commit: every caller in the current event-loop tick shares ONE disk sync.
        Await the returned future before replying, so no write is acknowledged before it is durable."""
        if self._pending is None:
            loop = asyncio.get_running_loop()
            self._pending = loop.create_future()
            loop.call_soon(self._flush_pending)   # runs after the other clients' ready handlers
        return self._pending

    def _flush_pending(self):
        fut, self._pending = self._pending, None
        try:
            self.file.flush()
            self._sync()
            fut.set_result(None)
        except Exception as e:
            fut.set_exception(e)

    def write(self, command: list):
        """
        Append a command to the AOF.

        Example:
            ["SET", "foo", "bar"]

        is stored as RESP:
            *3\\r\\n
            $3\\r\\nSET\\r\\n
            $3\\r\\nfoo\\r\\n
            $3\\r\\nbar\\r\\n
        """

        if not command:
            return

        encoded = RESPEncoder.encode(command)

        self.file.write(encoded)
        self.file.flush()

        self._sync()

    def _sync(self):
        """Force data onto the disk. On macOS, os.fsync() only reaches the drive's cache;
        F_FULLFSYNC waits for real storage, which is what Redis uses on macOS."""
        if sys.platform == "darwin":
            fcntl.fcntl(self.file.fileno(), fcntl.F_FULLFSYNC)
        else:
            os.fsync(self.file.fileno())

    def load(self):
        """
        Read and decode all complete commands from the AOF.

        A crash mid-write can leave a torn (incomplete or corrupt) tail. That
        command was never acknowledged, because replies wait for the sync, so
        dropping it is correct. The tail is also truncated from the file:
        otherwise new commands would be appended after the garbage and the
        next restart could not parse past it.

        Returns:
            List of commands.
        """

        if not self.filepath.exists():
            return []

        with open(self.filepath, "rb") as f:
            data = f.read()

        if not data:
            return []

        parser = RESPParser()
        parser.feed(data)

        commands = []
        good_end = 0  # byte offset just after the last complete command

        while parser._buffer:
            try:
                command, success = parser.parse()
            except ValueError:
                break  # corrupt bytes, not just an incomplete command

            if not success:
                break  # incomplete final command

            good_end = len(data) - len(parser._buffer)

            if command is None:
                continue

            if not isinstance(command, list):
                raise ValueError(
                    "Invalid AOF entry: expected RESP array"
                )

            commands.append(command)

        if good_end < len(data):
            self._truncate(good_end, len(data) - good_end)

        return commands

    def _truncate(self, offset: int, dropped: int):
        """Cut a torn tail off the file and make the truncation durable."""
        logging.warning(
            "AOF: dropping %d bytes of torn/corrupt tail at offset %d", dropped, offset
        )
        self.file.flush()
        os.truncate(self.filepath, offset)
        self._sync()

    def close(self):
        """Flush and close the AOF file."""

        if self.file and not self.file.closed:
            self.file.flush()
            self._sync()
            self.file.close()