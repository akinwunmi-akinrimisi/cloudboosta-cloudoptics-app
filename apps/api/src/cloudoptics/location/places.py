"""Where each AWS Region and Local Zone is, from AWS's own lists (ADR-035 §2).

**Regions.** Code, name and "Geography" ("The geography for a Region is the specific physical
location of its infrastructure.") from the table of the 34 Regions an AWS account provides,
https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html, read
25 Dec 2026.

**Local Zones.** A bill names a Local Zone by its network border group (``af-south-1-los-1``:
ingestion maps the zone ``af-south-1-los-1a`` to it, ``ingestion/focus.py``). Group, name and
Geography from "List of Local Zones",
https://docs.aws.amazon.com/local-zones/latest/ug/available-local-zones.html, read 25 Dec 2026.
A US zone's Geography names its state ("Georgia, United States of America"); the country is the
part after the last comma. Zones AWS lists only as announced (Nairobi ``af-south-1-nbo-1a`` and
Johannesburg on https://aws.amazon.com/about-aws/global-infrastructure/localzones/locations/,
read 25 Dec 2026) are not in the user guide's list, so they are not here.

Anything else (no Region on the line, ``global``, a GovCloud or China Region, a zone added after
25 Dec 2026) has no place: the map says "couldn't tell", never a guess (PRD principle 4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

PlaceKind = Literal["region", "local_zone"]

#: The countries LOC AC2 checks against.
IN_SCOPE = frozenset({"Nigeria", "Kenya"})


@dataclass(frozen=True)
class Place:
    code: str
    name: str
    country: str
    kind: PlaceKind
    #: A Local Zone's parent Region.
    parent: str | None = None


_REGIONS: tuple[tuple[str, str, str], ...] = (
    ("us-east-1", "US East (N. Virginia)", "United States of America"),
    ("us-east-2", "US East (Ohio)", "United States of America"),
    ("us-west-1", "US West (N. California)", "United States of America"),
    ("us-west-2", "US West (Oregon)", "United States of America"),
    ("af-south-1", "Africa (Cape Town)", "South Africa"),
    ("ap-east-1", "Asia Pacific (Hong Kong)", "Hong Kong"),
    ("ap-south-2", "Asia Pacific (Hyderabad)", "India"),
    ("ap-southeast-3", "Asia Pacific (Jakarta)", "Indonesia"),
    ("ap-southeast-5", "Asia Pacific (Malaysia)", "Malaysia"),
    ("ap-southeast-4", "Asia Pacific (Melbourne)", "Australia"),
    ("ap-south-1", "Asia Pacific (Mumbai)", "India"),
    ("ap-southeast-6", "Asia Pacific (New Zealand)", "New Zealand"),
    ("ap-northeast-3", "Asia Pacific (Osaka)", "Japan"),
    ("ap-northeast-2", "Asia Pacific (Seoul)", "South Korea"),
    ("ap-southeast-1", "Asia Pacific (Singapore)", "Singapore"),
    ("ap-southeast-2", "Asia Pacific (Sydney)", "Australia"),
    ("ap-east-2", "Asia Pacific (Taipei)", "Taiwan"),
    ("ap-southeast-7", "Asia Pacific (Thailand)", "Thailand"),
    ("ap-northeast-1", "Asia Pacific (Tokyo)", "Japan"),
    ("ca-central-1", "Canada (Central)", "Canada"),
    ("ca-west-1", "Canada West (Calgary)", "Canada"),
    ("eu-central-1", "Europe (Frankfurt)", "Germany"),
    ("eu-west-1", "Europe (Ireland)", "Ireland"),
    ("eu-west-2", "Europe (London)", "United Kingdom"),
    ("eu-south-1", "Europe (Milan)", "Italy"),
    ("eu-west-3", "Europe (Paris)", "France"),
    ("eu-south-2", "Europe (Spain)", "Spain"),
    ("eu-north-1", "Europe (Stockholm)", "Sweden"),
    ("eu-central-2", "Europe (Zurich)", "Switzerland"),
    ("il-central-1", "Israel (Tel Aviv)", "Israel"),
    ("mx-central-1", "Mexico (Central)", "Mexico"),
    ("me-south-1", "Middle East (Bahrain)", "Bahrain"),
    ("me-central-1", "Middle East (UAE)", "United Arab Emirates"),
    ("sa-east-1", "South America (São Paulo)", "Brazil"),
)

_US = "United States of America"
#: (network border group, group long name, country).
_LOCAL_ZONES: tuple[tuple[str, str, str], ...] = (
    ("us-east-1-atl-2", "US East (Atlanta) 2", _US),
    ("us-east-1-atl-1", "US East (Atlanta)", _US),
    ("us-east-1-bos-1", "US East (Boston)", _US),
    ("us-east-1-chi-2", "US East (Chicago) 2", _US),
    ("us-east-1-chi-1", "US East (Chicago)", _US),
    ("us-east-1-dfw-2", "US East (Dallas) 2", _US),
    ("us-east-1-dfw-1", "US East (Dallas)", _US),
    ("us-east-1-iah-2", "US East (Houston) 2", _US),
    ("us-east-1-iah-1", "US East (Houston)", _US),
    ("us-east-1-mci-1", "US East (Kansas City) 2", _US),
    ("us-east-1-mia-2", "US East (Miami) 2", _US),
    ("us-east-1-mia-1", "US East (Miami)", _US),
    ("us-east-1-msp-1", "US East (Minneapolis)", _US),
    ("us-east-1-nyc-2", "US East (New York City) 2", _US),
    ("us-east-1-nyc-1", "US East (New York City)", _US),
    ("us-east-1-phl-1", "US East (Philadelphia)", _US),
    ("us-west-2-den-1", "US West (Denver)", _US),
    ("us-west-2-hnl-1", "US West (Honolulu)", _US),
    ("us-west-2-las-2", "US West (Las Vegas) 2", _US),
    ("us-west-2-las-1", "US West (Las Vegas)", _US),
    ("us-west-2-lax-1", "US West (Los Angeles)", _US),
    ("us-west-2-phx-2", "US West (Phoenix) 2", _US),
    ("us-west-2-phx-1", "US West (Phoenix)", _US),
    ("us-west-2-pdx-1", "US West (Portland)", _US),
    ("us-west-2-sea-1", "US West (Seattle)", _US),
    ("us-east-1-bue-1", "Argentina (Buenos Aires)", "Argentina"),
    ("us-east-1-scl-1", "Chile (Santiago)", "Chile"),
    ("us-east-1-bog-1", "Colombia (Bogotá)", "Colombia"),
    ("us-east-1-lim-1", "Peru (Lima)", "Peru"),
    ("af-south-1-los-1", "Nigeria (Lagos)", "Nigeria"),
    ("ap-southeast-2-per-1", "Australia (Perth)", "Australia"),
    ("ap-south-1-del-1", "India (Delhi)", "India"),
    ("ap-south-1-ccu-1", "India (Kolkata)", "India"),
    ("ap-southeast-2-akl-1", "New Zealand (Auckland)", "New Zealand"),
    ("ap-southeast-1-mnl-1", "Philippines (Manila)", "Philippines"),
    ("ap-northeast-1-tpe-1", "Taiwan (Taipei)", "Taiwan"),
    ("ap-southeast-1-han-1", "Vietnam (Hanoi)", "Vietnam"),
    ("eu-north-1-cph-1", "Denmark (Copenhagen)", "Denmark"),
    ("eu-north-1-hel-1", "Finland (Helsinki)", "Finland"),
    ("eu-central-1-ham-1", "Germany (Hamburg)", "Germany"),
    ("eu-central-1-ath-1", "Greece (Athens)", "Greece"),
    ("eu-central-1-waw-1", "Poland (Warsaw)", "Poland"),
    ("eu-central-1-ist-1", "Turkey (Istanbul)", "Turkey"),
)


def _parent(group: str) -> str:
    # "af-south-1-los-1" -> "af-south-1" (the Local Zone ID "is the code of the Local Zone's
    # parent Region followed by an identifier for its location", the user guide above).
    return group.rsplit("-", 2)[0]


PLACES: dict[str, Place] = {
    **{code: Place(code, name, country, "region") for code, name, country in _REGIONS},
    **{
        group: Place(group, name, country, "local_zone", _parent(group))
        for group, name, country in _LOCAL_ZONES
    },
}


def place(region_id: str | None) -> Place | None:
    """Where a bill's Region id is, or ``None`` when AWS's lists don't say ("couldn't tell")."""
    if not region_id:
        return None
    return PLACES.get(region_id.strip())


def in_scope(found: Place | None) -> bool | None:
    """Inside Nigeria or Kenya (LOC AC2); ``None`` when the place is unknown."""
    return None if found is None else found.country in IN_SCOPE


#: The words a row's place is flagged with (review #227 item 6): neutral, never "inside" (read as
#: "compliant") and never the reader's own country (a founder question, ADR-035).
OUTSIDE = "Outside Nigeria and Kenya"
COULDNT_TELL = "Couldn't tell"


def flag(found: Place | None) -> str:
    """ "In Nigeria", "In Kenya", "Outside Nigeria and Kenya", or "Couldn't tell"."""
    if found is None:
        return COULDNT_TELL
    return f"In {found.country}" if found.country in IN_SCOPE else OUTSIDE
