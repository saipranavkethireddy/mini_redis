# mini_redis

A Redis-compatible in-memory key-value server written from scratch in Python. It speaks the Redis Serialization Protocol (RESP), so it works with `redis-cli` and standard Redis client libraries. It supports strings, hashes, TTL expiration, and append-only-file (AOF) persistence.

Built to understand how Redis works under the hood: wire protocols, event-loop networking, expiration strategies, and durability.

## Features

- **RESP parser and encoder.** Supports simple strings, errors, integers, bulk strings, and arrays. The parser is incremental, so it handles partial TCP reads and pipelined commands.
- **Async networking.** A single-threaded `asyncio` event loop serves many concurrent clients, the same model Redis itself uses.
- **Data types.** Strings and hashes, with Redis-style `WRONGTYPE` errors.
- **Redis-style errors.** Error replies keep their code, as in Redis: `ERR wrong number of arguments for 'get' command`, `WRONGTYPE Operation against a key holding the wrong kind of value`.
- **TTL expiration.** Keys expire passively: an expired key is removed when it is next accessed.
- **Durable AOF persistence with group commit.** Every write is appended to disk in RESP format, and no reply is sent until it is on disk. Writes that arrive together share one disk sync, so durability stays affordable under load. On startup the log is replayed to rebuild state. Relative expiries (`EXPIRE`, `SET ... EX`) are logged as absolute `EXPIREAT` timestamps, so TTLs stay correct across restarts.

## Supported commands

| Category   | Commands                                                     |
| ---------- | ------------------------------------------------------------ |
| Connection | `PING`, `ECHO`                                               |
| Strings    | `SET key value [EX seconds]`, `GET`, `DEL`, `EXISTS`, `INCR` |
| Hashes     | `HSET`, `HGET`, `HDEL`, `HGETALL`                            |
| Expiration | `EXPIRE`, `EXPIREAT`, `TTL`, `PERSIST`                       |

## Architecture

```
client ──TCP──▶ server.py (asyncio)
                   │
                   ▼
           RESPParser (bytes → command list)
                   │
                   ▼
           CommandDispatcher ──▶ string / hash / ttl handlers
                   │                        │
                   │                        ▼
                   │                     Store (dict + expiry map)
                   ▼
           AppendOnlyFile (write commands → appendonly.aof)
                   │
                   ▼
           RESPEncoder (result → bytes) ──▶ client
```

```
src/
├── server.py              # asyncio TCP server, AOF replay on startup
├── store.py               # in-memory engine: strings, hashes, TTL
├── protocol/
│   ├── resp_parser.py     # incremental RESP decoder
│   └── resp_encoder.py    # RESP encoder
├── commands/
│   ├── dispatcher.py      # routes command name → handler
│   ├── string_cmds.py
│   ├── hash_cmds.py
│   └── ttl_cmds.py
└── persistence/
    └── aof.py             # append-only file write + load
tests/                     # pytest suite
```

## Getting started

Requires Python 3.9+.

```bash
git clone https://github.com/saipranavkethireddy/mini_redis.git
cd mini_redis
python3 -m venv .venv && source .venv/bin/activate
python -m src.server        # listens on 127.0.0.1:6379
```

The server has no third-party dependencies. If a real Redis server is already using port 6379,
stop it first (on macOS: `brew services stop redis`).

Connect with `redis-cli` (on macOS: `brew install redis`):

```bash
$ redis-cli
127.0.0.1:6379> SET name pranav EX 60
"OK"
127.0.0.1:6379> GET name
"pranav"
127.0.0.1:6379> TTL name
(integer) 57
127.0.0.1:6379> HSET user city Hyderabad
(integer) 1
127.0.0.1:6379> HGETALL user
1) "city"
2) "Hyderabad"
```

Or use Python:

```python
import redis
r = redis.Redis(port=6379, decode_responses=True)
r.set("counter", 0)
r.incr("counter")
```

## Running tests

```bash
pip install -r requirements-dev.txt     # pytest, pytest-asyncio
python -m pytest -v
```

60 tests cover four layers:

- **Store:** data types, TTL logic (using a mocked clock, so no `sleep`), and WRONGTYPE errors.
- **Protocol:** RESP parsing and encoding, pipelined commands, partial reads, and malformed input.
- **Dispatcher:** every command, argument validation, and case-insensitive command names.
- **Server and AOF (integration):** real TCP connections, recovery after a protocol error, persistence of writes, and state restoration after a simulated restart.

Testing through the dispatcher and a real socket surfaced 8 bugs that store-level unit tests had missed. The git history shows the failing tests committed first, followed by one fix per commit.

One lesson from checking replies against real `redis-cli` output: an encoder test had been written against the server's existing output, so it locked in a bug (error replies came out as `ERR ERR ...`). The test now asserts Redis's actual format.

## Benchmarks

Measured with `redis-benchmark` on an Apple M4 MacBook Air (20,000 requests, 50 clients), against real
Redis 8 run with the same durability setting (`appendfsync always`). Requests per second; higher is better.

| Version                                     |       SET |         GET | SET, pipelined ×16 | GET, pipelined ×16 |
| ------------------------------------------- | --------: | ----------: | -----------------: | -----------------: |
| 1. Original (`os.fsync`)                    |    26,774 |      66,007 |             29,851 |             90,090 |
| 2. Truly durable sync, one per write        |       248 |      64,725 |                  – |                  – |
| 3. Group commit + batched replies (current) | **3,509** | **116,279** |         **50,378** |        **350,877** |
| Real Redis, `appendfsync always`            |     6,339 |     194,175 |            101,010 |          1,818,182 |

What the numbers showed:

1. **The first result was too good to be true.** Version 1 beat real Redis on SET by 4×. On macOS,
   `os.fsync()` only hands data to the drive's own cache, so a power cut can still lose it. Redis uses
   `fcntl(F_FULLFSYNC)` on macOS, which waits for the data to reach storage.
2. **Fair durability exposed the real cost.** With `F_FULLFSYNC`, each write paid for its own ~4 ms
   sync, and SET fell to 248/s while GET was unchanged.
3. **Group commit closed most of the gap.** Writes from every client in the same event-loop tick are
   appended first and synced together once, and replies go out only after that sync. Durable SET
   throughput rose 14× (248 → 3,509/s), about 55% of real Redis. Sending each read's replies in one
   write and removing per-command logging raised GET throughput 1.8× (3.9× when pipelined).

The trade-off is latency: a durable SET waits for its group's sync (p50 ≈ 14 ms), as in Redis with
`appendfsync always`. Redis's default, syncing once per second, trades up to a second of writes on a
crash for much higher throughput.

To reproduce (start Mini Redis on 6379, and Redis with
`redis-server --port 6380 --appendonly yes --appendfsync always --save ""`):

```bash
redis-benchmark -p 6379 -t set,get -n 20000 -c 50 -q
redis-benchmark -p 6379 -t set,get -n 20000 -c 50 -P 16 -q
```

Results vary between runs and machines; treat them as relative comparisons.

## Design notes

- **Why asyncio instead of threads.** Commands are cheap, in-memory operations, so one event loop avoids locks entirely and mirrors Redis's single-threaded model.
- **Passive expiration.** Expired keys are deleted lazily on access. Real Redis also runs active sampling to reclaim memory from keys that are never read again.
- **AOF durability and group commit.** Every write is synced to disk before it is acknowledged, the strongest durability setting. To avoid one ~4 ms sync per command, the server appends writes with `append()` and awaits a shared `commit()`: the first writer in an event-loop tick schedules a single sync with `loop.call_soon`, and every client that wrote in that tick waits on the same future. On macOS the sync uses `F_FULLFSYNC`, because `os.fsync()` stops at the drive's cache. Redis's default instead syncs once per second.
- **Absolute TTLs in the AOF.** A relative `EXPIRE k 10` replayed after a restart would wrongly reset the countdown, so expiries are logged as absolute timestamps, as real Redis does.

## Differences from real Redis

- **Status replies are bulk strings.** `SET` and `PING` reply with a bulk string (`$2\r\nOK`) rather than a simple string (`+OK`). Clients work the same; `redis-cli` just shows `"OK"` in quotes.
- **No inline commands.** Only RESP arrays are accepted, which is what every client library sends. Plain-text commands typed over telnet are not supported.
- **No `CONFIG`, `INFO` or `SELECT`.** Tools that call these at startup (such as `redis-benchmark`) print a warning and continue.

## Limitations and roadmap

- [ ] Active expiration (background sweep of keys with TTLs)
- [ ] AOF rewrite and compaction
- [ ] Lists, sets, and sorted sets
- [ ] Binary-safe values (values are currently decoded as UTF-8)
- [ ] Simple-string status replies (`+OK`, `+PONG`)
- [ ] `MULTI`/`EXEC` transactions and pub/sub
- [x] Benchmarks against real Redis using `redis-benchmark` (see [Benchmarks](#benchmarks))
- [ ] Configurable sync policy (`always` / `everysec` / `no`), as in Redis
- [ ] Faster parsing: the parser copies its buffer when an array is incomplete, which costs time on large pipelines
