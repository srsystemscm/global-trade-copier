"""A portfolio from the Portfolio Manager, turned into a slave's selection.

Which strategies a slave takes, and what share of each EA's signalled risk
it takes, are two halves of one decision -- and both were typed in by hand,
magic number by magic number. Chris, 2026-11-18: "I dont want to have to
(if possible) introduce a manual, error prone step like adding magic
numbers and their risk scale by hand."

PM already owns that answer. This reads the file it exports and writes the
two keys the engine already reads: `magic_filter`, which decides whether a
signal reaches the slave at all, and `risk_scale_by_magic`, which decides
what it stakes when it does. Neither is new, so an import needs no restart.

The contract is `docs/portfolio-import.md`, and it is the document PM is
written against. Everything here is a pure function over dicts: `parse`
reads a file, `plan` says what applying it would change, and `apply`
returns a new config. The route does the IO.

Nothing here fetches anything. The copier never calls PM -- the reporter is
push-only, which is what lets this run behind a VPS with no inbound route,
and a copier that pulled its own risk configuration from a web service
would have the market open while a failed GET decided which strategies it
was copying.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional

SCHEMA_PREFIX = "gtc.portfolio-import/"
SUPPORTED_MAJOR = 1

# Ten times what the EA staked is not a calibration, it is a typo or a unit
# mistake -- 50 meaning 50%. A genuine figure above this can still be set by
# hand, where a human is looking at that one number rather than at a file of
# forty.
MAX_RISK_SCALE = 10.0


class PortfolioImportError(ValueError):
    """The file cannot be applied, and nothing has been written."""


@dataclass(frozen=True)
class Strategy:
    magic: int
    risk_scale: float
    name: Optional[str] = None
    account: Optional[str] = None


@dataclass(frozen=True)
class Portfolio:
    id: str
    name: Optional[str] = None
    revision: Any = None
    exported_at: Optional[str] = None
    strategies: List[Strategy] = field(default_factory=list)

    @property
    def magics(self) -> List[int]:
        return [s.magic for s in self.strategies]


def parse(document: Any) -> Portfolio:
    """Read an export, or raise PortfolioImportError saying what is wrong.

    Unknown fields are ignored at every level: PM adds fields for its own
    reasons and this has no business failing on one. What is checked is
    only what gets written.
    """
    if not isinstance(document, dict):
        raise PortfolioImportError(
            "a portfolio export is a JSON object; this file is a "
            f"{type(document).__name__}")

    _check_schema(document.get("schema"))

    meta = document.get("portfolio")
    if not isinstance(meta, dict) or not str(meta.get("id") or "").strip():
        raise PortfolioImportError(
            "the file does not say which portfolio it is: "
            "`portfolio.id` is required")

    raw = document.get("strategies")
    if not isinstance(raw, list) or not raw:
        # An empty selection and no selection are opposites that read
        # identically as a boolean -- the reasoning that already refuses
        # `{"allow": []}`. An empty list is what an export looks like when
        # something went wrong producing it.
        raise PortfolioImportError(
            "this portfolio lists no strategies. An empty selection is not "
            "the same as taking everything, so it is refused rather than "
            "written: a slave given one would silently stop trading")

    strategies: List[Strategy] = []
    seen: Dict[int, Strategy] = {}
    for index, entry in enumerate(raw):
        parsed = _strategy(entry, index)
        earlier = seen.get(parsed.magic)
        if earlier is not None:
            # Which risk_scale wins is not a thing to guess at.
            if earlier.risk_scale != parsed.risk_scale:
                raise PortfolioImportError(
                    f"magic {parsed.magic} appears twice with different risk "
                    f"scales ({earlier.risk_scale:g} and "
                    f"{parsed.risk_scale:g})")
            # The same magic on two masters. magic_filter and
            # risk_scale_by_magic are keyed by magic ALONE -- they have no
            # master dimension, unlike `routes`, which has its own
            # `account` -- so there is no way to apply this and no way to
            # pick one. Better found here than the first evening both
            # masters signal at once.
            if (earlier.account or None) != (parsed.account or None):
                raise PortfolioImportError(
                    f"magic {parsed.magic} is listed for two masters "
                    f"({earlier.account!r} and {parsed.account!r}). A slave's "
                    f"strategy selection and its per-strategy risk scales are "
                    f"keyed by magic number alone, so the two cannot be told "
                    f"apart once written")
            continue
        seen[parsed.magic] = parsed
        strategies.append(parsed)

    return Portfolio(
        id=str(meta["id"]).strip(),
        name=_text(meta.get("name")),
        revision=meta.get("revision"),
        exported_at=_text(meta.get("exported_at")),
        strategies=strategies,
    )


def _check_schema(value: Any) -> None:
    text = str(value or "")
    if not text.startswith(SCHEMA_PREFIX):
        raise PortfolioImportError(
            f"this does not look like a portfolio export: `schema` is "
            f"{value!r}, expected something starting {SCHEMA_PREFIX!r}")
    version = text[len(SCHEMA_PREFIX):]
    try:
        major = int(version.split(".", 1)[0])
    except ValueError:
        raise PortfolioImportError(
            f"cannot read a version out of schema {text!r}") from None
    if major != SUPPORTED_MAJOR:
        # A later major may mean something different by a field this
        # version recognises, which is worse than not reading it at all.
        raise PortfolioImportError(
            f"this copier reads {SCHEMA_PREFIX}{SUPPORTED_MAJOR}.x and the "
            f"file is {text}")


def _strategy(entry: Any, index: int) -> Strategy:
    where = f"strategies[{index}]"
    if not isinstance(entry, dict):
        raise PortfolioImportError(f"{where} is not an object")

    raw_magic = entry.get("magic")
    # bool is an int in Python, and True would read as magic 1.
    if isinstance(raw_magic, bool) or not isinstance(raw_magic, int):
        if isinstance(raw_magic, str) and raw_magic.strip().lstrip("-").isdigit():
            raw_magic = int(raw_magic.strip())
        else:
            raise PortfolioImportError(
                f"{where} has magic {entry.get('magic')!r}, which is not a "
                f"whole number. 0 IS a real magic -- a trade placed by hand "
                f"-- so it is only the unreadable ones that are refused")

    if "risk_scale" not in entry or entry["risk_scale"] is None:
        raise PortfolioImportError(
            f"{where} (magic {raw_magic}) has no risk_scale. The file has to "
            f"say what share of this EA's signal the slave takes; 1 is a "
            f"value, not a default to assume on its behalf")
    try:
        scale = float(entry["risk_scale"])
    except (TypeError, ValueError):
        raise PortfolioImportError(
            f"{where} (magic {raw_magic}) has risk_scale "
            f"{entry['risk_scale']!r}, which is not a number") from None

    if scale < 0:
        # Not a smaller position: an inverted one.
        raise PortfolioImportError(
            f"{where} (magic {raw_magic}) has a negative risk_scale "
            f"({scale:g})")
    if scale > MAX_RISK_SCALE:
        raise PortfolioImportError(
            f"{where} (magic {raw_magic}) has risk_scale {scale:g}. Anything "
            f"above {MAX_RISK_SCALE:g} is a typo or a unit mistake far more "
            f"often than it is a decision -- 50 meaning 50% -- so an import "
            f"will not write it. Set it by hand if it is meant")

    name = entry.get("name") or entry.get("strategy") or entry.get("label")
    account = entry.get("account")
    return Strategy(
        magic=raw_magic,
        risk_scale=scale,
        name=_text(name),
        account=None if account is None else str(account),
    )


def _text(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# What `source.kind` says, and why it is not a new word.
#
# The reporter already sends this block to the Operations hub --
# `snapshot.slaves[].magic_filter` carries `source` verbatim -- and
# docs/hub-reporter.md settled the value as "ops_hub_registry" before this
# importer existed. The hub's registry IS its portfolio manager: one thing
# that names a magic number and groups magics into portfolios.
#
# This wrote "portfolio_manager" for an afternoon, which would have had the
# hub read every imported selection as hand-written. A second word for one
# thing is exactly the drift docs/hub-reporter.md records having already
# happened once on this endpoint, so the agreed one wins.
#: How a document is applied to a slave's existing selection.
#:
#: REPLACE is the default and the original meaning: the document IS the
#: slave's book, so a magic it does not mention is one the slave stops
#: taking. ADD exists because strategies arrive one at a time -- a G1 unit
#: approved on its own, assigned to a slave that already runs a portfolio
#: -- and re-exporting the whole book to add one line invites the mistake
#: of exporting a stale one.
#:
#: The cost of ADD is real and is the reason REPLACE stays the default:
#: after an additive import no single document describes what the slave
#: takes. `contributors` below is what keeps that answerable.
MODE_REPLACE = "replace"
MODE_ADD = "add"
MODES = (MODE_REPLACE, MODE_ADD)

SOURCE_KIND = "ops_hub_registry"

# Read back as well, so a selection written during that afternoon is still
# recognised as an import rather than reported as a replaced hand edit.
KNOWN_SOURCE_KINDS = (SOURCE_KIND, "portfolio_manager")


def source_block(portfolio: Portfolio, now: Optional[float] = None,
                 mode: str = MODE_REPLACE) -> Dict[str, Any]:
    """Where a selection came from, recorded and never acted on."""
    stamp = time.gmtime(now if now is not None else time.time())
    block: Dict[str, Any] = {
        "kind": SOURCE_KIND,
        # Recorded, because without it an additive import would label the
        # slave "portfolio X rev N" while it actually holds X plus
        # whatever else was added -- a provenance that reads as precise
        # and is wrong. Absent means replace, which is how every selection
        # written before this reads.
        "mode": mode,
        # NEW BESIDE THE AGREED FIELDS, and additive: the shape in
        # docs/hub-reporter.md carries the portfolio's NAME and revision,
        # and a name is not a key. Chris asked for one: "the portfolios
        # from PM could/should have an ID that GTC can use however it
        # needs as well." A hub that does not know the field ignores it.
        "portfolio_id": portfolio.id,
        "imported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", stamp),
    }
    if portfolio.name is not None:
        block["portfolio"] = portfolio.name
    if portfolio.revision is not None:
        block["revision"] = portfolio.revision
    if portfolio.exported_at is not None:
        block["exported_at"] = portfolio.exported_at
    return block


def apply(config: Mapping[str, Any], portfolio: Portfolio,
          now: Optional[float] = None, mode: str = MODE_REPLACE) -> Dict[str, Any]:
    """The slave's config with this portfolio's selection on it.

    READ-MODIFY-WRITE, because PATCH /slaves/{id} replaces config_json
    wholesale: every key this import does not own -- sizing, routes,
    masters, the roll, the splitter, the chase -- is carried across exactly
    as it was.

    MODE_REPLACE, the default, REPLACES the selection rather than merging
    it. A magic the file does not mention is one the slave stops taking,
    which is the only reading of "this is the portfolio" that cannot
    quietly leave a strategy running after it was taken out of the book.

    MODE_ADD merges: the strategies in the document are added to what the
    slave already takes, and a magic in both is updated to the document's
    scale. For assigning one newly approved strategy to a slave that is
    already running a book, without re-exporting that book and risking a
    stale copy of it.
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}, not {mode!r}")

    out = dict(config)
    entries = [_allow_entry(s, portfolio) for s in portfolio.strategies]
    scales = {str(s.magic): s.risk_scale for s in portfolio.strategies}
    source = source_block(portfolio, now, mode)

    if mode == MODE_ADD:
        held = _selected_magics(config)
        if held is None:
            # ADDING TO "EVERYTHING" WOULD NARROW IT TO ONE. The slave
            # takes every strategy today, so writing a selection of this
            # document alone is the largest possible restriction wearing
            # the word "add". Refused rather than guessed at: the caller
            # means either replace, or a scale with no filter.
            raise ValueError(
                "this slave has no strategy selection, so it takes every "
                "strategy. Adding to that would narrow it to only the "
                f"{len(portfolio.strategies)} in this file, which is the "
                "opposite of adding -- import it as a replacement instead."
            )
        new_magics = {s.magic for s in portfolio.strategies}
        # The document's entries win where they overlap, and everything
        # else the slave already selected is carried across untouched.
        kept = [e for e in _held_entries(config) if e.get("magic") not in new_magics]
        entries = kept + entries
        merged = dict(_scales(config.get("risk_scale_by_magic")))
        merged.update({s.magic: s.risk_scale for s in portfolio.strategies})
        scales = {str(m): v for m, v in sorted(merged.items())}
        # Every import that contributed, so "where did magic 310001 come
        # from" has an answer after the book is assembled from several.
        source["contributors"] = _contributors(config) + [
            {k: v for k, v in source.items()
             if k in ("portfolio_id", "portfolio", "revision", "imported_at")}
            | {"magics": sorted(new_magics)}
        ]

    out["magic_filter"] = {"allow": entries, "source": source}
    # Written for every strategy, 1.0 included: the file is the record of
    # what was decided, and an absent key would make "unscaled on purpose"
    # indistinguishable from "never mentioned".
    out["risk_scale_by_magic"] = scales
    return out


def _held_entries(config: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The slave's current allow entries, as written.

    Read from the config rather than rebuilt from the parsed filter, so a
    label or a note somebody put on an entry by hand survives an additive
    import instead of being flattened to a bare magic.
    """
    raw = (config.get("magic_filter") or {})
    allow = raw.get("allow") if isinstance(raw, Mapping) else None
    out: List[Dict[str, Any]] = []
    for entry in allow or []:
        if isinstance(entry, Mapping) and entry.get("magic") is not None:
            out.append(dict(entry))
        elif isinstance(entry, int):
            out.append({"magic": entry})
    return out


def _contributors(config: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """What previous imports contributed, for an additive one to extend."""
    previous = _previous_import(config)
    raw = (config.get("magic_filter") or {})
    source = raw.get("source") if isinstance(raw, Mapping) else None
    if isinstance(source, Mapping) and isinstance(source.get("contributors"), list):
        return [dict(c) for c in source["contributors"] if isinstance(c, Mapping)]
    if previous is None:
        return []
    # A selection imported before contributors existed: one contributor,
    # credited with every magic the slave takes today.
    held = _selected_magics(config)
    return [dict(previous) | {"magics": sorted(held) if held else []}]


def _allow_entry(strategy: Strategy, portfolio: Portfolio) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"magic": strategy.magic}
    if strategy.name is not None:
        entry["strategy"] = strategy.name
    if portfolio.name is not None:
        entry["portfolio"] = portfolio.name
    # Recorded per entry as well as checked above, so a later version that
    # does key by master has the answer already stored rather than having
    # to ask for the file again.
    if strategy.account is not None:
        entry["account"] = strategy.account
    return entry


def plan(config: Mapping[str, Any], portfolio: Portfolio,
         mode: str = MODE_REPLACE) -> Dict[str, Any]:
    """What applying this would change, for someone about to decide.

    Returned for a dry run and again for the real thing, so what was
    approved and what happened are the same words.

    An ADDITIVE plan reports `selection_after` -- the whole book, not the
    delta. After an additive import no single document describes what the
    slave takes, so a preview showing only what this file adds would be
    accurate and useless: the question the operator has is what the slave
    ends up running.
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}, not {mode!r}")

    before_scales = _scales(config.get("risk_scale_by_magic"))
    before_magics = _selected_magics(config)
    if mode == MODE_ADD:
        # Not an error here: plan() is what the UI calls to SHOW the
        # refusal apply() would raise, so it has to survive the case.
        after_magics = set(portfolio.magics) | set(before_magics or ())
    else:
        after_magics = set(portfolio.magics)

    changed: List[Dict[str, Any]] = []
    unchanged = 0
    for s in portfolio.strategies:
        was = before_scales.get(s.magic)
        if was is None:
            if s.risk_scale != 1.0:
                changed.append({"magic": s.magic, "from": None, "to": s.risk_scale})
            else:
                unchanged += 1
        elif was != s.risk_scale:
            changed.append({"magic": s.magic, "from": was, "to": s.risk_scale})
        else:
            unchanged += 1

    return {
        "mode": mode,
        # Spelled out rather than left for the caller to infer from mode:
        # the two modes differ in what they do to the magics NOT in the
        # file, which is exactly what a reader is deciding about.
        "keeps_unmentioned_magics": mode == MODE_ADD,
        # Only ADD can be refused for the state the slave is in, and the
        # UI needs to say so before the button is pressed rather than
        # after. See apply().
        "refused": (
            "this slave takes every strategy, so adding would narrow it to "
            "only this file -- import it as a replacement instead"
            if mode == MODE_ADD and before_magics is None else None
        ),
        "selection_after": sorted(after_magics),
        "portfolio": {
            "id": portfolio.id,
            "name": portfolio.name,
            "revision": portfolio.revision,
        },
        "strategies": len(portfolio.strategies),
        "magics_added": sorted(after_magics - before_magics)
        if before_magics is not None else sorted(after_magics),
        "magics_removed": sorted(before_magics - after_magics)
        if before_magics is not None else [],
        # None means the slave takes every strategy today, which is not the
        # same as taking none of them -- and an import narrows it to a list
        # for the first time, which is the largest change this can make.
        "narrows_from_every_magic": before_magics is None and mode == MODE_REPLACE,
        "scales_changed": changed,
        "unchanged": unchanged,
        "replaces_import": _previous_import(config),
    }


def _selected_magics(config: Mapping[str, Any]):
    """The magics this slave takes today, or None for 'every strategy'."""
    from app import magic_filter

    try:
        selection = magic_filter.parse(config)
    except ValueError:
        # A selection that will not parse is refused at PATCH time, so this
        # is a config written before that check or edited by hand. Treating
        # it as "everything" would understate what the import changes.
        return set()
    if selection.accept_none:
        return set()
    if selection.allow is None:
        return None
    return set(selection.allow)


def _scales(raw: Any) -> Dict[int, float]:
    out: Dict[int, float] = {}
    for key, value in (raw or {}).items():
        try:
            out[int(key)] = float(value)
        except (TypeError, ValueError):
            continue
    return out


def _previous_import(config: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """The PM import already on this slave, if there is one.

    So that re-importing the same portfolio at a newer revision is visibly
    that, and dropping a different portfolio on top of one is visibly that.
    """
    block = config.get("magic_filter")
    if not isinstance(block, dict):
        return None
    source = block.get("source")
    if not isinstance(source, dict) or source.get("kind") not in KNOWN_SOURCE_KINDS:
        return None
    return {
        "portfolio_id": source.get("portfolio_id"),
        "portfolio": source.get("portfolio"),
        "revision": source.get("revision"),
        "imported_at": source.get("imported_at"),
    }


# ------------------------------------------------------------ removing one
#
# APPLYING A PORTFOLIO IS NOT ITS OWN INVERSE. An import writes two keys --
# the selection and the per-strategy scales -- and removing only the one
# you can see leaves the other behind: the slave goes back to taking every
# strategy, and silently halves two of them because `risk_scale_by_magic`
# still says so.
#
# Seen on mt5-icm-1 on 2026-11-18, minutes after the first live import:
# `magic_filter` deleted by hand, `{"120002": 0.5, "121002": 1,
# "121003": 0.5}` still in force, and the only sign of it a "+3 EA" badge
# that read like a stale display.


def removal_plan(config: Mapping[str, Any]) -> Dict[str, Any]:
    """What removing the portfolio from this slave would change.

    Describes what is ACTUALLY THERE rather than what an import would have
    left, because the two drift: a selection can be edited or deleted by
    hand, and the scales outlive it.
    """
    selection = _selected_magics(config)
    scales = _scales(config.get("risk_scale_by_magic"))
    return {
        "portfolio": _previous_import(config),
        # None means no allow-list: the slave already takes everything, so
        # removal only has the scales to answer for.
        "magics_dropped": [] if selection is None else sorted(selection),
        "scales_dropped": [
            {"magic": m, "scale": s} for m, s in sorted(scales.items())
        ],
        # The mirror of narrows_from_every_magic, and just as worth saying:
        # a slave that took three strategies will take ALL of them again,
        # which is the largest change removal can make.
        "widens_to_every_magic": selection is not None,
        # A selection nobody imported -- hand-written, or left over. Removal
        # still clears it, because a half-removed import is the state this
        # exists to prevent, but it should not be mistaken for undoing
        # something this hub did.
        "was_imported": _previous_import(config) is not None,
        "nothing_to_remove": selection is None and not scales,
    }


def remove(config: Mapping[str, Any]) -> Dict[str, Any]:
    """The slave's config with the portfolio taken off it.

    BOTH keys, always, whichever of them is present. Read-modify-write like
    `apply`, so sizing, routes, masters and every limit are carried across
    untouched.

    The slave goes back to taking every strategy, which is what no
    `magic_filter` means -- not "accept none", which is a different and
    deliberate setting that has to be written on purpose.
    """
    out = dict(config)
    out.pop("magic_filter", None)
    out.pop("risk_scale_by_magic", None)
    return out
