"""`FakeForge`: a scripted `Forge` for tests, so a flow test never starts a real `gh`/`glab`.

It holds one `PRInfo` per number (set up front by the test) -- approvers included: a test
plays a bot's or a person's approval by setting `approvals` and `approvals_known` on it, as
an adapter that read them would -- scripts the review threads and
the merge answer, and records every port call in `calls` so a test can assert what an adapter
was asked. It reaches nothing outside the process. A test scripts a canned
`ForgeUnavailable`/`ForgeError` by putting it in `script[method]`; that raise happens instead
of the call recording, exactly as the real adapter answers "could not ask" / "asked, and no"
without a "call" for the test to read.
"""

from __future__ import annotations

from ..forge import CheckRow, Forge, ForgeUnavailable, PRInfo, ReviewRow, Thread, tail
from . import fake


@fake
class FakeForge(Forge):
    def __init__(self, name: str = "github") -> None:
        self.name = name
        #: number -> PRInfo; `view` returns (and `find` matches on) this table.
        self.requests: dict[int, PRInfo] = {}
        #: number -> list[Thread]; `threads` returns this table (empty when absent).
        self._threads: dict[int, list[Thread]] = {}
        #: method name -> one canned raise, raised instead of the call recording.
        self.script: dict[str, Exception] = {}
        #: The string `merge` returns (the forge's answer), scripted by the test.
        self.merge_answer: str = "merged"
        self.calls: list[tuple] = []
        #: number -> the check states one poll after another (`script_checks`); each
        #: `checks` call plays the next and the last one stays, as a forge settles.
        self._checks: dict[int, list[list[CheckRow]]] = {}
        #: number -> list[ReviewRow]; log_ref -> the whole log text.
        self.reviews_by: dict[int, list[ReviewRow]] = {}
        self.logs: dict[str, str] = {}
        #: the bases a merge only enqueues on (`base_queued`)
        self.queued_bases: set[str] = set()

    def script_checks(self, number: int, *polls: list[CheckRow]) -> None:
        """The checks `checks(number)` returns, one list per poll, in order."""
        self._checks[number] = [list(p) for p in polls]

    def _answer(self, method: str, *args: object) -> None:
        if method in self.script:
            raise self.script[method]
        self.calls.append((method, *args))

    def _info(self, number: int) -> PRInfo:
        """The stored `PRInfo` for `number`, fabricated once (and stored) when absent."""
        if number not in self.requests:
            self.requests[number] = PRInfo(number=number)
        return self.requests[number]

    def find(self, head: str) -> PRInfo | None:
        self._answer("find", head)
        for info in self.requests.values():
            if info.head == head:
                return info
        return None

    def create(self, *, head, base, title, body, draft, labels, reviewers) -> PRInfo:
        self._answer("create", head, base, title, body, draft, labels, reviewers)
        number = max(self.requests, default=0) + 1
        info = PRInfo(number=number, head=head, base=base, draft=draft)
        self.requests[number] = info
        return info

    def view(self, number: int) -> PRInfo:
        self._answer("view", number)
        return self._info(number)

    def merge(self, number: int, *, strategy: str, head_sha: str, auto: bool) -> str:
        self._answer("merge", number, strategy, head_sha, auto)
        return self.merge_answer

    def base_queued(self, base: str) -> bool | None:
        try:
            self._answer("base_queued", base)
        except ForgeUnavailable:
            return None
        return base in self.queued_bases

    def set_base(self, number: int, base: str) -> None:
        self._answer("set_base", number, base)
        self._info(number).base = base

    def threads(self, number: int) -> list[Thread]:
        self._answer("threads", number)
        return self._threads.get(number, [])

    def reply(self, number: int, thread_id: str, body: str) -> None:
        self._answer("reply", number, thread_id, body)

    def resolve(self, number: int, thread_id: str) -> None:
        self._answer("resolve", number, thread_id)

    def checks(self, number: int) -> list[CheckRow]:
        self._answer("checks", number)
        polls = self._checks.get(number) or [[]]
        return list(polls.pop(0) if len(polls) > 1 else polls[0])

    def check_log(self, ref: str, max_chars: int) -> str:
        self._answer("check_log", ref, max_chars)
        if ref not in self.logs:
            raise ValueError(f"{ref!r} is not a log this fake knows")
        return tail(self.logs[ref], max_chars)

    def reviews(self, number: int) -> list[ReviewRow]:
        self._answer("reviews", number)
        return list(self.reviews_by.get(number, []))
