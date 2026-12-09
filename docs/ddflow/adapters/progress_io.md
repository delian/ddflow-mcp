# Adapter family `progress_io`

Port: **ProgressQueue**, declared in `ddflow/adapters/progress_io.py`.

- **Default adapter:** `bounded_progress_queue(maxsize)` returns a caller-owned stdlib bounded
  FIFO. `maxsize` must be positive; zero is rejected rather than becoming an unbounded queue.
  `put_nowait` and `get_nowait` preserve frame identity and contents, FIFO order, and the exact
  `queue.Full` / `queue.Empty` behavior; `empty()` is only an instantaneous observation.
- **Reuse:** `_ObservedLines` (ddflow/surfaces/mcp/_serve.py) uses this factory for the bounded
  read-ahead whose size is `mcp.read_ahead_max`; reading ahead only marks tokened calls queued
  for progress and never runs them concurrently.
- **No guarantee:** the queue does not guarantee client delivery, completion or cancellation.
  Progress heartbeats keep only the client's idle (inactivity) timer alive; they do not extend
  or solve a wall-clock timeout (research R6292874f9e).
- **Fake:** `FakeProgressQueue` in `ddflow/adapters/fakes/progress_io.py` subclasses the same
  stdlib queue and only records successful operations.
- **Conformance:** `tests/test_adapter_progress_io.py` covers real/fake parity, capacities,
  identity/FIFO and errors.
- **Message bound:** `mcp.progress_max_message_chars` (default `500`, at least 1, never unlimited)
  caps the Unicode characters kept from a tool's progress line; the tool's result is not shortened.
- **Deferred writer:** `mcp.progress_queue_max` (default `1`, at least 1, never unbounded) bounds the
  frames a call retains while its client is not accepting them; more are coalesced, never blocking the call.
