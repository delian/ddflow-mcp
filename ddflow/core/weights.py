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

#: A server or provider written before the id with a colon (`ollama:qwen3:32b`). A list, not a
#: pattern: `qwen:32b` is a model and its tag.
_SERVER = re.compile(
    r"^(?:ollama|openai|anthropic|google|vertex|bedrock|openrouter|lmstudio|vllm|hosted_vllm"
    r"|llamacpp|local):"
)
#: Bedrock's `[region.]vendor.` before the model and `-vN:M` after it.
_BEDROCK = re.compile(
    r"^(?:(?:us|eu|apac|global)\.)?(?:anthropic|meta|mistral|cohere|amazon|ai21)\."
    r"(?=claude|llama|mistral|mixtral|command|titan|nova|jamba|j2)"
)
_BEDROCK_REV = re.compile(r"-v\d+:\d+$")

_START = r"(?<![a-z0-9])(?<!\d\.)"
_END = r"(?!\.\d|[a-z0-9])"

#: Quantisation, precision and file format: the same weights, stored differently.
_FORMAT = re.compile(
    r"(?<![a-z0-9])(?:i?q[1-8](?:-(?:k|0|1|s|m|l|xs|xxs|xl|nl))*|(?:bf|fp|f)(?:4|8|16|32)|nf4"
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
_DEPLOYMENT_TAG_COLONS = 2


def _leaf(model: str) -> str:
    """The id without its repository path and bracketed suffix, lowercased."""
    return re.sub(r"\[[^\]]*\]", "", model.strip().lower()).rsplit("/", 1)[-1].strip()


def _parts(model: str) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """(name, sizes, stamps) of an id; an empty name when it names no model."""
    s = _leaf(model)
    if re.match(r"^(?:bedrock:)?(?:(?:us|eu|apac|global)\.)?ai21\.j2-", s):
        s = re.sub(r"-v\d+$", "", s)
    # A provider deployment can add an unnamed prefix before another server tag:
    # `acme:qwen3:32b`. It has two colons, unlike a model tag such as `qwen3:32b`.
    if s.count(":") >= _DEPLOYMENT_TAG_COLONS:
        head, rest = s.split(":", 1)
        if head and re.search(r":(?:latest|cloud|free|local|q\d|[a-z]*\d+(?:\.\d+)?[bm])", rest):
            s = rest
    s = _SERVER.sub("", s)
    s = _BEDROCK_REV.sub("", _BEDROCK.sub("", s))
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


def same_weights(one: str, other: str) -> bool:
    """Do the two ids name the same weights, as far as their text can show?"""
    if _leaf(one) and _leaf(one) == _leaf(other):
        return True
    a, asize, astamp = _parts(one)
    b, bsize, bstamp = _parts(other)
    if not a or a != b:
        return False
    return all(not x or not y or x == y for x, y in ((asize, bsize), (astamp, bstamp)))
