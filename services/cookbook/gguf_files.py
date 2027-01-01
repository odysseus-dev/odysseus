"""Choosing which files of a Hugging Face GGUF repository to download.

A repository holds the same model many times, once per quant, often in several
parts, and next to it helper files that are not the model: draft heads, vision
projectors, calibration data. File names are the only guide to which is which.
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase

import httpx

_QUANT = r"(?:UD-)?(?:I?Q\d+(?:_[A-Z0-9]+)*|TQ\d(?:_\d)?|(?:MX|NV)FP4(?:_MOE)?|BF16|FP?16|FP?32)"
_QUANT_IN_NAME = re.compile(rf"(?:^|[-_. ])({_QUANT})(?=[-. ]|$)", re.I)
_QUANT_ONLY = re.compile(_QUANT, re.I)
_PART = re.compile(r"-\d{5}-of-\d{5}$")
_PROJECTOR = re.compile(r"(?:^|[-_./])mmproj", re.I)
_HELPER = re.compile(r"mmproj|imatrix|(?:^|/)(?:mtp|dflash|eagle\d?|draft)[-_/]", re.I)
# Names become arguments of a command, so an odd one is never offered.
_USABLE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.+=/-]*\.gguf", re.I)
_SIZES = ("K_M", "K_XL", "K_L", "K_S", "K")


@dataclass(frozen=True)
class Choice:
    files: list[str]
    quant: str
    note: str = ""
    problem: str = ""  # why none of the repository's models was chosen


async def list_files(repo_id: str, token: str = "", timeout: float = 15) -> dict[str, int]:
    """The files of a repository and their sizes. Raises ``httpx.HTTPError`` when it cannot be read."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        resp = await client.get(f"https://huggingface.co/api/models/{repo_id}?blobs=true", headers=headers)
        resp.raise_for_status()
        data = resp.json()
    siblings = data.get("siblings") if isinstance(data, dict) else None
    return {
        item["rfilename"]: item.get("size") or 0
        for item in siblings or [] if isinstance(item, dict) and isinstance(item.get("rfilename"), str)
    }


def quant_of(path: str) -> str:
    """The quant a GGUF file is stored in, such as ``Q4_K_M``, or an empty string."""
    folder, _, name = _PART.sub("", path[:-len(".gguf")]).rpartition("/")
    found = _QUANT_IN_NAME.findall(name) or _QUANT_IN_NAME.findall(folder.rpartition("/")[2])
    return found[-1].upper() if found else ""


def models_by_quant(files: Iterable[str]) -> dict[str, list[str]]:
    """The model files of a repository, without helper files, grouped by quant."""
    grouped = defaultdict(list)
    for path in files:
        if _USABLE.fullmatch(path) and not _HELPER.search(path):
            grouped[quant_of(path)].append(path)
    return dict(grouped)


def patterns_for(quant: str) -> list[str]:
    """The patterns for one quant, for when the file list is not known.

    ``Q6_K`` must not match ``Q6_K_L``, and names come in upper and lower case.
    The first pattern is for a file that is named after its quant only. Older
    versions of ``hf`` use the last one, which fits most repositories.
    """
    letters = "".join(f"[{c.upper()}{c.lower()}]" if c.isalpha() else c for c in quant)
    return [f"{letters}[-.]*gguf", f"*[-._/]{letters}[-.]*gguf"]


def wanted_quant(include: str | None) -> str:
    """The quant a pattern such as ``*Q4_K_M*`` asks for, or an empty string."""
    if not include or "*" not in include:
        return ""
    name = re.sub(r"\.gguf$", "", include.rpartition("/")[2], flags=re.I).strip("*").strip("-._")
    return name.upper() if _QUANT_ONLY.fullmatch(name) else ""


def _bits(label: str) -> str:
    found = re.search(r"(?:Q|INT|FP|W)(\d+)", label, re.I)
    return found.group(1) if found else ""


def _closest(wanted: str, available: dict[str, list[str]]) -> str | None:
    """The stored quant to use for one that is missing, if one takes as much memory."""
    if list(available) == [""]:
        return ""
    plain = wanted.removeprefix("UD-")
    bits = _bits(plain)

    def order(quant):
        size = quant.partition(f"Q{bits}_")[2]
        rank = _SIZES.index(size) if size in _SIZES else len(_SIZES)
        return (quant.removeprefix("UD-") != plain, "IQ" in quant, rank, quant)

    same_bits = [quant for quant in available if bits and _bits(quant) == bits]
    return min(same_bits, key=order, default=None)


def _projector(files: Iterable[str]) -> list[str]:
    """The file that lets a vision model see. Without it, llama.cpp refuses images."""
    found = [path for path in files if _USABLE.fullmatch(path) and _PROJECTOR.search(path)]
    preferred = ("F16", "BF16", "Q8_0")
    found.sort(key=lambda path: preferred.index(quant_of(path)) if quant_of(path) in preferred else len(preferred))
    return found[:1]


def choose(files: Iterable[str], include: str | None) -> Choice | None:
    """Turn what was asked for into files that exist.

    Returns ``None`` when the request needs no help: the repository has no GGUF
    model, or the pattern is the caller's own and matches something.
    """
    available = models_by_quant(files)
    if not available:
        return None
    names = ", ".join(sorted(quant or "one without a quant in its name" for quant in available))
    note = ""
    if include:
        quant = wanted_quant(include)
        if not quant and any(fnmatchcase(path, include) for path in files):
            return None
        if not quant or quant not in available:
            label = quant or include.strip("*")
            quant = _closest(label.upper(), available)
            if quant is None:
                return Choice([], "", problem=f"This repository has no {label} file. It has: {names}.")
            note = f"There is no {label} file here, so {quant or 'the only version'} is used."
    elif len(available) == 1:
        quant = next(iter(available))
    else:
        return Choice([], "", problem=(
            f"This repository holds the model in several versions. Choose one, for example "
            f"'*{next(quant for quant in available if quant)}*', or '*' for all of them. It has: {names}."))
    return Choice(sorted(available[quant]) + _projector(files), quant, note)
