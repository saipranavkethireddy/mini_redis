import asyncio
import fcntl
import os
import sys
from pathlib import Path

from src.protocol.resp_encoder import RESPEncoder
from src.protocol.resp_parser import RESPParser


class AppendOnlyFile:
    """
    Append Only File (AOF) persistence and recovery.

    Every write command is stored using RESP encoding and replayed on startup
    to reconstruct the store.

    Durability: nothing is acknowledged to a client until it is on disk. To keep
    that guarantee without paying one disk sync per command, the server uses
    group commit: commands are appended with append(), and every client that
    wrote during the same event-loop tick awaits commit(), which performs ONE
    sync for all of them (the same idea Redis uses for appendfsync always).
    """

    def __init__(self, filepath="appendonly.aof"):
        self.filepath = Path(filepath)

        # Open in binary append mode. Creates the file if it doesn't exist.
        self.file = open(self.filepath, "ab")

        # Future shared by every writer waiting on the next group commit.
        self._pending = None

    # ------------------------------------------------------------------
    # Disk sync
    # ------------------------------------------------------------------

    def _sync(self):
        """Force written data onto the disk.

        On macOS, os.fsync() only pushes data to the drive's own cache, so a
        power cut can still lose it. F_FULLFSYNC waits for real storage, which
        is what Redis itself uses on macOS.
        """
        if sys.platform == "darwin":
            fcntl.fcntl(self.file.fileno(), fcntl.F_FULLFSYNC)
        else:
            os.fsync(self.file.fileno())

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------

    def write(self, command: list):
        """Append a command and sync it immediately (one sync per command).

        Used by tests and simple callers. The server uses append() + commit().
        """
        if not command:
            return
        self.file.write(RESPEncoder.encode(command))
        self.file.flush()
        self._sync()

    def append(self, command: list):
        """Buffer a command in the AOF without syncing it yet."""
        if command:
            self.file.write(RESPEncoder.encode(command))

    def commit(self) -> "asyncio.Future":
        """Group commit.

        Returns a future that completes once everything appended so far is on
        disk. All callers in the same event-loop tick share one future, so 50
        clients writing at once cost one sync instead of 50. Callers must await
        it before replying, so no write is acknowledged before it is durable.
        """
        if self._pending is None:
            loop = asyncio.get_running_loop()
            self._pending = loop.create_future()
            # call_soon runs on the next loop iteration, after the other
            # clients' handlers that are already ready have appended theirs.
            loop.call_soon(self._flush_pending)
        return self._pending

    def _flush_pending(self):
        fut, self._pending = self._pending, None
        try:
            self.file.flush()
            self._sync()
        except Exception as e:  # report the failure to every waiting client
            fut.set_exception(e)
        else:
            fut.set_result(None)

    # ------------------------------------------------------------------
    # Recovery
    # ------------------------------------------------------------------

    def load(self):
        """Read and decode all commands from the AOF."""
        if not self.filepath.exists():
            return []

        with open(self.filepath, "rb") as f:
            data = f.read()

        if not data:
            return []

        parser = RESPParser()
        parser.feed(data)

        commands = []

        while parser._buffer:
            command, success = parser.parse()

            if not success:
                # Ignore an incomplete final command (e.g. crash mid-write).
                break

            if command is None:
                continue

            if not isinstance(command, list):
                raise ValueError("Invalid AOF entry: expected RESP array")

            commands.append(command)

        return commands

    def close(self):
        """Flush, sync and close the AOF file."""
        if self.file and not self.file.closed:
            self.file.flush()
            self._sync()
            self.file.close()
