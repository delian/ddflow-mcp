"""The signed channel (L4, later and optional): an operator approves a gated command by an
SSH signature over the canonical payload, verified offline against the signer list -- the one
channel a same-uid agent cannot forge on its own, and the one the agent may courier because it
cannot alter it (D-RA-3, D-RA-Q4-r2, research/remote-approvals.md section 5).

The flow, split across the operator and the agent:

1. ddflow renders the CANONICAL text to sign -- the ask id, the canonical digest, the outcome
   and the request expiry -- and hands it to the operator (`payload_text`).
2. The operator signs it where their key lives, naming the namespace::

       ssh-keygen -Y sign -n ddflow-approval -f ~/.ssh/id_ed25519 < payload

   and hands back the armored signature (any channel; even through the agent).
3. ddflow VERIFIES the signature against ``[approvals].signers`` (public keys, or the commit
   allowed-signers file), then records the answer at level 4 via the ``signed`` channel, and
   registers a level verifier that re-checks the signature from the answered row alone
   (``services/ask/engine.LEVEL_VERIFIERS``).

ddflow never creates, stores or copies a key (D-CM-7/D-CM-Q4Q5): it holds PUBLIC keys and only
verifies. The private key stays where the operator signs. If ``ssh-keygen`` is missing the
channel is ``unavailable``, never ``passed`` (r-unavailable-not-pass).
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...config import Config
from ...core.model import fold
from ..actors import resolve_actor
from ..ask import engine as E

#: The SSH signature namespace (D-RA-3 section 5): the same string at sign and verify.
NAMESPACE = "ddflow-approval"
#: The channel word recorded on the answer and its level verifier's key.
VIA = "signed"
#: The assurance level a verified signature records (L4).
LEVEL = 4


class ChannelUnavailable(RuntimeError):
    """The signed channel cannot verify here: ssh-keygen is missing, or no signers are set.

    That is ``unavailable``, never ``passed`` (r-unavailable-not-pass)."""


@dataclass(frozen=True)
class Result:
    """What `verify_signature` found: the signature holds (``ok``), by which principal."""

    ok: bool
    principal: str = ""
    message: str = ""

    def __bool__(self) -> bool:
        return self.ok


def tool() -> str | None:
    """``ssh-keygen`` on PATH, or None (then the channel is unavailable)."""
    return shutil.which("ssh-keygen")


def payload_text(ask_id: str, digest: str, outcome: str, expires_at: str) -> str:
    """The canonical text the operator signs: the namespace, the ask id, the digest, the
    outcome and the expiry (the whole block is signed, so any edit breaks the signature)."""
    return (
        f"namespace={NAMESPACE}\n"
        f"ask={ask_id}\n"
        f"digest={digest}\n"
        f"outcome={outcome}\n"
        f"expires={expires_at}\n"
    )


def _expand(path: str, repo: str | Path | None) -> Path:
    p = Path(path).expanduser()
    if not p.is_absolute() and repo is not None:
        p = Path(repo) / p
    return p


def _read_lines(path: str | Path | None) -> list[str]:
    if not path:
        return []
    p = Path(path)
    try:
        return [ln.rstrip("\n") for ln in p.read_text().splitlines() if ln.strip()]
    except OSError:
        return []


def _git_allowed_signers(repo: str | Path | None) -> Path | None:
    """The commit allowed-signers file git config names (``gpg.ssh.allowedSignersFile``), the
    COMMIT signing list the approvals fall back to (D-RA-Q4-r2), or None."""
    git = shutil.which("git")
    if not git:
        return None
    cmd = [git, "config", "--get", "gpg.ssh.allowedSignersFile"]
    if repo is not None:
        cmd = [git, "-C", str(repo), "config", "--get", "gpg.ssh.allowedSignersFile"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    val = out.stdout.strip()
    return _expand(val, repo) if val else None


def signers_entries(cfg: Config | None, repo: str | Path | None = None) -> list[str]:
    """The allowed-signers entries to verify against (each ``principal key``, one per line),
    from ``[approvals].signers`` or the commit allowed-signers file. Empty = not configured."""
    knob = getattr(getattr(cfg, "approvals", None), "signers", None) if cfg is not None else None
    if knob and isinstance(knob, str):  # a path to an allowed-signers file
        return _read_lines(_expand(knob, repo))
    if knob and isinstance(knob, (list, tuple)):  # allowed-signers entries: "principal key"
        return [str(ln) for ln in knob if str(ln).strip()]
    return _read_lines(_git_allowed_signers(repo))


def _run(cmd: list[str], *, payload: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, input=payload, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ChannelUnavailable(f"ssh-keygen could not run: {exc}") from exc


def verify_signature(
    payload: str,
    signature: str,
    *,
    signers: list[str] | None = None,
    cfg: Config | None = None,
    repo: str | Path | None = None,
) -> Result:
    """Verify ``signature``, an armored SSH signature over exactly ``payload``, against the
    signer list. Returns ``Result``; raises `ChannelUnavailable` when the channel cannot run.

    A same-uid agent can replay a signature only for this exact payload -- single-use and
    expiring (the ask engine), and it cannot make one for anything else (no key, no touch)."""
    exe = tool()
    if exe is None:
        raise ChannelUnavailable(
            "ssh-keygen is not on PATH: the signed channel is unavailable (never 'passed')"
        )
    sig = signature.strip()
    if not sig.startswith("-----BEGIN SSH SIGNATURE-----"):
        return Result(
            False,
            "",
            "the signature is not an armored SSH signature: "
            "pass the whole -----BEGIN SSH SIGNATURE----- block",
        )
    entries = [ln for ln in (signers or signers_entries(cfg, repo)) if ln.strip()]
    if not entries:
        raise ChannelUnavailable(
            "no approval signers are configured: set [approvals].signers (or the commit "
            "allowed-signers file); the signed channel is unavailable (never 'passed')"
        )
    with tempfile.TemporaryDirectory(prefix="ddflow-ra-signed-") as td:
        sig_path = Path(td) / "answer.sig"
        sig_path.write_text(sig + "\n")
        signer_path = Path(td) / "allowed_signers"
        signer_path.write_text("\n".join(entries) + "\n")
        found = _run(
            [exe, "-Y", "find-principals", "-f", str(signer_path), "-s", str(sig_path)],
            payload="",
        )
        principals = [p for p in found.stdout.splitlines() if p.strip()]
        if not principals:
            return Result(False, "", "no configured signer signed this signature")
        # find-principals matches the KEY, not the namespace; verify checks both together.
        principal = principals[0]
        checked = _run(
            [
                exe,
                "-Y",
                "verify",
                "-f",
                str(signer_path),
                "-I",
                principal,
                "-n",
                NAMESPACE,
                "-s",
                str(sig_path),
            ],
            payload=payload,
        )
        if checked.returncode != 0:
            detail = checked.stderr.strip() or "the signature does not verify"
            return Result(False, principal, detail)
        return Result(True, principal, f"Good {NAMESPACE!r} signature for {principal}")


def answer(
    log,
    cfg: Config,
    ask_id: str,
    outcome: str,
    *,
    signature: str,
    signers: list[str] | None = None,
    actor=None,
    now: float | None = None,
    repo: str | Path | None = None,
) -> str:
    """Verify ``signature`` over ``outcome`` of ask ``ask_id`` and record the answer at level 4.

    The signature must be over the CANONICAL payload for THIS ask and THIS outcome; anything
    else is refused before the answer is recorded. Returns the report line."""
    state = fold(log.read_all(), strict=False)
    row = E.get(state, ask_id)
    if row is None:
        raise E.AskRefused(f"no ask {ask_id}")
    if row.get("type") != E.APPROVAL:
        raise E.AskRefused(f"{ask_id} is a question, not an approval")
    repo = repo if repo is not None else getattr(cfg, "root", None)
    found = verify_signature(
        payload_text(row["id"], row["digest"], outcome, row["expires_at"]),
        signature,
        signers=signers,
        cfg=cfg,
        repo=repo,
    )
    if not found:
        raise E.AskRefused(found.message)
    signer = actor or resolve_actor(
        cfg,
        f"signed:{found.principal}",
        credential_role=cfg.agent.operator_role,
        authenticated=True,
    )
    E.answer(
        log, cfg, ask_id, outcome, actor=signer, digest=row["digest"],
        via=VIA, level=LEVEL, proof=signature, now=now,
    )  # fmt: skip
    return f"{ask_id} {outcome} by {found.principal} (signed, level L{LEVEL})"


def verify(row: dict[str, Any], cfg: Config | None = None) -> bool:
    """Re-check a recorded signed answer from the row alone (the level verifier): the stored
    signature must still verify over THIS row's ask, digest, outcome and expiry. A line an
    agent appended by hand claims level 4 but no signature verifies, so it is not believed."""
    if row.get("via") != VIA:
        return False
    signature = str(row.get("proof", ""))
    if not signature.strip():
        return False
    try:
        found = verify_signature(
            payload_text(
                row["id"], row["digest"], row.get("outcome", ""), row.get("expires_at", "")
            ),
            signature,
            cfg=cfg,
            repo=getattr(cfg, "root", None) if cfg is not None else None,
        )
    except ChannelUnavailable:
        return False
    return found.ok


E.LEVEL_VERIFIERS[VIA] = verify
