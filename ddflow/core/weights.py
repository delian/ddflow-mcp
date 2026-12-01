"""Do two model ids name the same weights? Pure text rules, no catalog and no server.

One set of weights is spelled many ways: a repository prefix (`Qwen/Qwen3-32B`), a server tag
(`qwen3:32b`, `:latest`, `[1m]`), a quantisation or file format (`-q4_k_m`, `-AWQ`, `.gguf`),
a serving word (`-Instruct`) or a release stamp. Reviewer independence must see through all of
them, because the author's own model never counts (D-reviewer-independence-soft).

Where an id leaves a part out (no size, no release stamp), the two are NOT shown to differ and
are taken as the same: the error that costs a review is better than the one that passes the
author's own work. A deployment's private suffix cannot be recognised from the text.
"""

from __future__ import annotations

import re
from collections.abc import Callable

#: Known server prefixes also accept a bare, unversioned model after the colon.
_SERVER = re.compile(
    r"^(?:ollama|openai|anthropic|google|vertex|bedrock|openrouter|lmstudio|vllm|hosted_vllm"
    r"|llamacpp|local):"
)
#: Bedrock's `[region.]vendor.` and `-vN:M`, with the older Jurassic `-vN` form.
_BEDROCK_REV = re.compile(r"-v\d+:\d+$")
_BEDROCK_PROVIDER = re.compile(r"^(?:(?:us|eu|apac|global)\.)?[a-z][a-z0-9-]*\.(?=[a-z])")
_JURASSIC_PROVIDER = re.compile(r"^(?:(?:us|eu|apac|global)\.)?ai21\.(?=j2-)")
_PROVIDER_PREFIX = re.compile(r"^([a-z][a-z0-9_.-]*):(?=[a-z])")

_START = r"(?<![a-z0-9])(?<!\d\.)"
_END = r"(?!\.\d|[a-z0-9])"

#: Quantisation, precision and file format: the same weights, stored differently.
_FORMAT = re.compile(
    r"(?<![a-z0-9])(?:(?:q4-0|iq4-nl)-(?:4-[48]|8-8)"
    r"|i?q[1-8](?:-(?:k|0|1|s|m|l|xs|xxs|xl|nl))*|tq[12]-0"
    r"|(?:mx|nv)fp4|f8-e4m3|(?:bf|fp|f)(?:4|8|16|32)|nf4"
    r"|int[48]|[2-8]-?bit|\d+(?:\.\d+)?-?bpw|w\d+a\d+|awq|gptq|exl[23]|gguf|ggml|mlx|bnb|dwq"
    r"|qat|ud|i1|imat(?:rix)?|safetensors|onnx|unsloth|quant(?:ized)?)(?![a-z0-9])"
)
#: Words a server or repository adds without naming other weights.
_SERVING = re.compile(r"(?<![a-z0-9])(?:instruct|it|chat|hf|latest|cloud|free|local)(?![a-z0-9])")
#: A release stamp: a date, a four-digit `MMDD`/`YYMM`, or a `v0.N` revision.
_STAMP = re.compile(_START + r"(?:20\d{2}-?\d{2}-?\d{2}|\d{4}|v0\.\d+)" + _END)
#: A parameter count (`32b`, `1.5b`, `8x7b`, `135m`).
_SIZE = re.compile(_START + r"(?:\d+x)?\d+(?:\.\d+)?[bm]" + _END)
#: The active-parameter count of a mixture model (`30b-a3b`), left out by many servers.
_ACTIVE = re.compile(_START + r"a\d+b" + _END)
#: An organisation repeated in front of the model's own name (`Meta-Llama`, `google gemma`).
_ORGS = ("meta", "google", "mistralai")
_Parts = tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]


def _leaf(model: str) -> str:
    """The id without its repository path and bracketed suffix, lowercased."""
    return re.sub(r"\[[^\]]*\]", "", model.strip().lower()).rsplit("/", 1)[-1].strip()


def _parts(s: str) -> _Parts:
    """(name, sizes, stamps) of an id; an empty name when it names no model."""
    s = _SERVER.sub("", s)
    jurassic = _JURASSIC_PROVIDER.match(s)
    if jurassic:
        s = re.sub(r"-v\d+$", "", s[jurassic.end() :])
    s = _BEDROCK_REV.sub("", s)
    s = re.sub(r"[\s_:@-]+", "-", s)
    s = _SERVING.sub("", _FORMAT.sub("", s))
    stamps = tuple(x.replace("-", "") for x in _STAMP.findall(s))
    s = _STAMP.sub("", s)
    s = _ACTIVE.sub("", s)
    sizes = tuple(sorted(_SIZE.findall(s)))
    name = re.findall(r"[a-z]+|\d+", _SIZE.sub("", s))
    while len(name) > 1 and (name[0] in _ORGS or name[0] == name[1]):
        name = name[1:]
    return tuple(name), sizes, stamps


def _identities(model: str, is_model: Callable[[str], bool]) -> list[tuple[_Parts, bool]]:
    """Canonical forms and whether each still needs evidence from the other id."""
    model = _SERVER.sub("", model)
    identities = [(_parts(model), False)]
    prefix = _PROVIDER_PREFIX.match(model)
    target = model
    needs_match = False
    if prefix and not is_model(prefix[1]):
        target = model[prefix.end() :]
        needs_match = not is_model(target)
    elif _BEDROCK_REV.search(model):
        target = _BEDROCK_PROVIDER.sub("", model)
    if target != model:
        candidate = _parts(target)
        name, sizes, stamps = candidate
        # A colon can also separate a model from its tag. Require a full model
        # spelling after a custom prefix before comparing it as a second identity.
        if name and (len(name) > 1 or sizes or stamps or not needs_match):
            identities.append((candidate, needs_match))
    return identities


def same_weights(one: str, other: str, *, is_model: Callable[[str], bool]) -> bool:
    """Do the two ids name the same weights, as far as their text can show?"""
    one, other = _leaf(one), _leaf(other)
    if one and one == other:
        return True
    others = _identities(other, is_model)
    return any(
        a
        and a == b
        and not (a_needs_match and b_needs_match)
        and all(not x or not y or x == y for x, y in ((asize, bsize), (astamp, bstamp)))
        for (a, asize, astamp), a_needs_match in _identities(one, is_model)
        for (b, bsize, bstamp), b_needs_match in others
    )
