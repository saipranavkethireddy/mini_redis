import asyncio
import logging

# Protocol
from src.protocol.resp_encoder import RESPEncoder
from src.protocol.resp_parser import RESPParser

# Storage & Dispatcher
from src.store import Store
from src.commands.dispatcher import CommandDispatcher

# Persistence
from src.persistence.aof import AppendOnlyFile


logging.basicConfig(
    level=logging.WARNING,   # INFO logs every command, which dominates throughput
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler()]
)


class RedisServer:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 6379,
        aof_filename: str = "appendonly.aof"
    ):
        self.host = host
        self.port = port

        # Storage engine
        self.store = Store()

        # Command router
        self.dispatcher = CommandDispatcher(self.store)

        # Persistence
        self.aof = AppendOnlyFile(aof_filename)

    async def handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter
    ):
        peer = writer.get_extra_info("peername")
        logging.info(f"Client connected from {peer}")

        parser = RESPParser()

        try:
            while True:
                data = await reader.read(65536)

                if not data:
                    logging.info(f"Client {peer} disconnected")
                    break

                # Give incoming bytes to our RESP parser
                parser.feed(data)

                # A single TCP read can contain multiple commands.
                # Replies are collected and sent together after the batch,
                # once any writes in it are safely on disk.
                replies = []
                wrote = False

                while True:
                    try:
                        command, success = parser.parse()
                    except Exception as e:
                        logging.error(
                            f"Protocol error from {peer}: {e}"
                        )
                        parser._buffer.clear()
                        replies.append(RESPEncoder.encode(
                            Exception(f"Protocol error: {e}")
                        ))
                        break

                    # Message is incomplete.
                    # Wait for more data from the client.
                    if not success:
                        break

                    if command is None:
                        continue

                    logging.debug(f"Command: {command}")

                    # Execute command
                    result = self.dispatcher.dispatch(command)

                    # Persist successful writes
                    if self._log_write(command, result):
                        wrote = True

                    replies.append(RESPEncoder.encode(result))

                # Group commit: one disk sync for every write in this batch
                # (and for other clients writing in the same loop tick).
                # Replies go out only after the data is durable.
                if wrote:
                    await self.aof.commit()

                if replies:
                    writer.write(b"".join(replies))
                    await writer.drain()

        except asyncio.CancelledError:
            pass

        except Exception as e:
            logging.error(
                f"Error handling client {peer}: {e}"
            )

        finally:
            writer.close()
            await writer.wait_closed()

    WRITE_COMMANDS = {
        "SET", "DEL", "INCR", "HSET", "HDEL", "EXPIRE", "EXPIREAT", "PERSIST"
    }

    def _log_write(self, command, result) -> bool:
        """Append a successful write to the AOF. Returns True if anything was logged.

        Relative expiries (EXPIRE, SET ... EX) are logged as absolute EXPIREAT
        timestamps, so replaying the log after a restart does not reset TTLs.
        """
        if isinstance(result, Exception):
            return False

        cmd_name = str(command[0]).upper()
        if cmd_name not in self.WRITE_COMMANDS:
            return False

        key = command[1] if len(command) > 1 else None
        expires_at = self.store._expires.get(key)

        if cmd_name == "EXPIRE":
            if result != 1 or expires_at is None:
                return False          # key did not exist: nothing changed
            self.aof.append(["EXPIREAT", key, str(expires_at)])
        elif cmd_name == "SET" and len(command) == 5 and expires_at is not None:
            self.aof.append(["SET", key, command[2]])
            self.aof.append(["EXPIREAT", key, str(expires_at)])
        else:
            self.aof.append(command)
        return True

    async def start(self):
        """
        Recover the database from the AOF file and
        then start the TCP server.
        """

        # ------------------------------------------------
        # 1. Recover previous state from AOF
        # ------------------------------------------------

        commands = self.aof.load()

        if commands:
            logging.info(
                f"Restoring state from AOF "
                f"({len(commands)} commands)"
            )

            for command in commands:
                result = self.dispatcher.dispatch(command)

                if isinstance(result, Exception):
                    logging.error(
                        f"Failed to replay command: {command}"
                    )

        # ------------------------------------------------
        # 2. Start TCP server
        # ------------------------------------------------

        server = await asyncio.start_server(
            self.handle_client,
            self.host,
            self.port
        )

        logging.info(
            f"Mini Redis server listening on "
            f"{self.host}:{self.port}"
        )

        try:
            async with server:
                await server.serve_forever()

        finally:
            self.aof.close()


if __name__ == "__main__":
    redis_server = RedisServer()

    try:
        asyncio.run(redis_server.start())

    except KeyboardInterrupt:
        logging.info("Server shutting down gracefully...")
        