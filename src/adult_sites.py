"""Optional adult and gambling block list for the private browser.

This is a curated safety filter, not a general content-classification system.
It blocks known adult and gambling domains and their dedicated TLDs at the
browser network layer, and the live-browser HTTP routes reject them before
navigation.
"""

from __future__ import annotations

from urllib.parse import urlsplit

ADULT_DOMAINS = frozenset({
    "adult.com",
    "bangbros.com",
    "beeg.com",
    "blacked.com",
    "bongacams.com",
    "brazzers.com",
    "cam4.com",
    "camsoda.com",
    "chaturbate.com",
    "deeper.com",
    "digitalplayground.com",
    "e621.net",
    "eporner.com",
    "fansly.com",
    "hanime.tv",
    "hentaihaven.xxx",
    "hqporner.com",
    "jasmin.com",
    "livejasmin.com",
    "manyvids.com",
    "motherless.com",
    "myfreecams.com",
    "naughtyamerica.com",
    "nhentai.net",
    "onlyfans.com",
    "porn.com",
    "pornhub.com",
    "redgifs.com",
    "redtube.com",
    "realitykings.com",
    "rule34.xxx",
    "spankbang.com",
    "stripchat.com",
    "thumbzilla.com",
    "tushy.com",
    "txxx.com",
    "vixen.com",
    "xhamster.com",
    "xnxx.com",
    "xvideos.com",
    "xvideos2.com",
    "youporn.com",
})

GAMBLING_DOMAINS = frozenset({
    "1xbet.com",
    "22bet.com",
    "888casino.com",
    "888poker.com",
    "888sport.com",
    "bc.game",
    "bet.com",
    "bet365.com",
    "bet9ja.com",
    "betano.com",
    "betfair.com",
    "betika.com",
    "betmgm.com",
    "betonline.ag",
    "betrivers.com",
    "betsson.com",
    "betus.com",
    "betvictor.com",
    "betway.com",
    "betwinner.com",
    "bovada.lv",
    "bwin.com",
    "caesars.com",
    "casumo.com",
    "cloudbet.com",
    "coral.co.uk",
    "dafabet.com",
    "draftkings.com",
    "espnbet.com",
    "fanduel.com",
    "ggpoker.com",
    "hardrockbet.com",
    "jackpotcity.com",
    "ladbrokes.com",
    "leovegas.com",
    "melbet.com",
    "mostbet.com",
    "mybookie.ag",
    "nitrogensports.eu",
    "paddypower.com",
    "partypoker.com",
    "pinnacle.com",
    "pointsbet.com",
    "pokerstars.com",
    "pokerstars.net",
    "roobet.com",
    "royalvegas.com",
    "sportsbet.com.au",
    "spinpalace.com",
    "stake.com",
    "sportybet.com",
    "unibet.com",
    "williamhill.com",
    "wsop.com",
})

BLOCKED_DOMAINS = ADULT_DOMAINS | GAMBLING_DOMAINS

ADULT_TLDS = (".xxx", ".porn", ".sex", ".adult")
GAMBLING_TLDS = (".bet", ".casino", ".poker", ".bingo", ".lottery", ".vegas")
BLOCKED_TLDS = ADULT_TLDS + GAMBLING_TLDS

ADULT_BLOCK_MESSAGE = (
    "Adult and gambling sites are blocked. You can turn this off in Settings → Browser."
)
CUSTOM_BLOCK_MESSAGE = "This site is blocked by the administrator."


def host_from_url(url: str | None) -> str:
    try:
        host = (urlsplit(str(url or "").strip()).hostname or "").strip().lower()
    except ValueError:
        return ""
    return host.rstrip(".")


def is_blocked_host(host: str | None, extra_domains: frozenset[str] = frozenset()) -> bool:
    host = str(host or "").strip().lower().rstrip(".")
    if not host:
        return False
    if any(host == domain or host.endswith("." + domain) for domain in extra_domains):
        return True
    if any(host == domain or host.endswith("." + domain) for domain in BLOCKED_DOMAINS):
        return True
    return any(host == tld[1:] or host.endswith(tld) for tld in BLOCKED_TLDS)


def is_blocked_url(url: str | None, extra_domains: frozenset[str] = frozenset()) -> bool:
    return is_blocked_host(host_from_url(url), extra_domains)


def is_adult_host(host: str | None) -> bool:
    return is_blocked_host(host)


def is_adult_url(url: str | None) -> bool:
    return is_blocked_url(url)


def route_patterns(
    extra_domains: frozenset[str] = frozenset(),
    *,
    include_builtin: bool = True,
) -> tuple[str, ...]:
    patterns: list[str] = []
    domains = set(extra_domains)
    if include_builtin:
        domains.update(BLOCKED_DOMAINS)
    for domain in domains:
        patterns.append(f"**//*{domain}/**")
    if include_builtin:
        for tld in BLOCKED_TLDS:
            patterns.append(f"**//*{tld}/**")
            patterns.append(f"**//{tld[1:]}/**")
    return tuple(patterns)
